"""FE-25 real Celery worker subprocess, Redis broker DB 15, and PostgreSQL recovery tests."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import pytest
import redis
from PIL import Image
from celery import Celery
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.database import Base
from app.models.job_dispatch_outbox import JobDispatchOutbox
from app.models.processing_job import ProcessingJob
from app.services import image_storage_service, maintenance_gate
from app.services.job_service import recover_stale_processing_jobs, stage_and_create_job
from app.services.outbox_service import dispatch_outbox_event_for_job
from app.worker.celery_app import celery_app

TEST_REDIS_URL = "redis://127.0.0.1:6379/15"
TEST_QUEUE = "fe25_test_queue"


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(30, 150, 210)).save(buf, format="PNG")
    return buf.getvalue()


def _spawn_test_worker(
    *,
    pg_url: str,
    storage_root: Path,
    log_file: Path,
    sleep_seconds: float = 0.0,
    started_flag: Path | None = None,
) -> subprocess.Popen:
    flag_str = str(started_flag) if started_flag is not None else ""
    runner = f"""
import time
from pathlib import Path
from app.core.config import settings
from app.services import image_storage_service
from app.worker import tasks as worker_tasks
from app.worker.celery_app import celery_app

settings.STORAGE_BACKEND = "local"
settings.STORAGE_ROOT = Path({str(storage_root)!r})
image_storage_service.STORAGE_ROOT = Path({str(storage_root)!r})
image_storage_service._storage_instance = None
settings.WORKER_PRELOAD_MODEL = False

celery_app.conf.broker_url = {TEST_REDIS_URL!r}
celery_app.conf.result_backend = {TEST_REDIS_URL!r}
celery_app.conf.task_default_queue = {TEST_QUEUE!r}

class TestModel:
    def remove_background(self, img):
        flag = {flag_str!r}
        if flag:
            Path(flag).write_text("started", encoding="utf-8")
        if {sleep_seconds!r} > 0:
            time.sleep({sleep_seconds!r})
        return img.convert("RGBA")

worker_tasks.get_or_load_model = lambda _name: TestModel()
celery_app.worker_main(["worker", "--pool=solo", "-Q", {TEST_QUEUE!r}, "--loglevel=INFO", "--without-gossip", "--without-mingle"])
"""
    parsed = urlparse(pg_url)
    env = os.environ.copy()
    env["DATABASE_URL"] = pg_url
    if parsed.hostname:
        env["DB_HOST"] = parsed.hostname
    if parsed.port:
        env["DB_PORT"] = str(parsed.port)
    if parsed.username:
        env["DB_USER"] = parsed.username
    if parsed.password:
        env["DB_PASSWORD"] = parsed.password
    if parsed.path and parsed.path.strip("/"):
        env["DB_NAME"] = parsed.path.strip("/")
    env["CELERY_BROKER_URL"] = TEST_REDIS_URL
    env["CELERY_RESULT_BACKEND"] = TEST_REDIS_URL
    env["WORKER_PRELOAD_MODEL"] = "false"
    env["WORKER_METRICS_ENABLED"] = "false"
    fh = open(log_file, "w", encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-c", runner],
        env=env,
        stdout=fh,
        stderr=subprocess.STDOUT,
    )


def test_effective_celery_configuration_matches_safety_requirements():
    conf = celery_app.conf
    assert conf.get("task_acks_late") is True
    assert conf.get("task_reject_on_worker_lost") is True
    assert conf.get("task_acks_on_failure_or_timeout") is True
    assert conf.get("worker_prefetch_multiplier") == 1
    assert conf.get("worker_concurrency") == 1
    assert conf.get("task_time_limit") == 300
    assert conf.get("task_soft_time_limit") == 240
    assert set((conf.get("beat_schedule") or {}).keys()) == {
        "recover-stale-processing-jobs",
        "reconcile-stale-queued-jobs",
        "cleanup-expired-guest-jobs",
    }


def test_real_redis_broker_and_worker_subprocess_lifecycle_and_crash_recovery(tmp_path, monkeypatch):
    pg_url = os.getenv("FE14_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("FE14_TEST_POSTGRES_URL not set; skipping real Celery worker subprocess test")

    redis_client = redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True, socket_connect_timeout=2)
    try:
        redis_client.ping()
    except Exception:
        pytest.skip("Live Redis not available on 127.0.0.1:6379")

    redis_client.flushdb()
    storage_root = tmp_path / "fe25_storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(maintenance_gate, "_get_redis_client", lambda: redis_client)

    engine = create_engine(pg_url, future=True)
    Base.metadata.create_all(engine)
    PgSession = sessionmaker(bind=engine, expire_on_commit=False)

    orig_broker = celery_app.conf.broker_url
    orig_backend = celery_app.conf.result_backend
    monkeypatch.setenv("CELERY_BROKER_URL", TEST_REDIS_URL)
    monkeypatch.setenv("CELERY_RESULT_BACKEND", TEST_REDIS_URL)
    sender_app = Celery("fe25_sender", set_as_current=False)
    sender_app.conf.broker_url = TEST_REDIS_URL
    sender_app.conf.result_backend = TEST_REDIS_URL

    proc1 = None
    proc2 = None
    try:
        # 1. Happy path + duplicate redelivery guard with real Celery worker subprocess
        log1 = tmp_path / "worker1.log"
        proc1 = _spawn_test_worker(pg_url=pg_url, storage_root=storage_root, log_file=log1)
        with PgSession() as db:
            job1, _ = stage_and_create_job(
                db,
                user_id=None,
                original_filename="fe25-ok.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )
            job1_id = job1.id
            dispatch_outbox_event_for_job(
                db,
                job1_id,
                publish_fn=lambda j, _r: sender_app.send_task(
                    "app.worker.tasks.process_background_removal",
                    args=[str(j.id)],
                    task_id=str(j.id),
                    queue=TEST_QUEUE,
                ),
            )

        deadline = time.monotonic() + 45.0
        completed = False
        last_status = None
        last_err = None
        while time.monotonic() < deadline:
            with PgSession() as db:
                row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job1_id))
                if row is not None:
                    last_status = row.status
                    last_err = row.error_message
                    if row.status == "completed":
                        completed = True
                        break
            time.sleep(0.5)
        if not completed:
            qlen = redis_client.llen(TEST_QUEUE)
            proc1.terminate()
            proc1.wait(timeout=5)
            log_text = log1.read_text(encoding="utf-8", errors="replace")[-1200:] if log1.exists() else ""
            raise AssertionError(
                f"Worker did not complete job1 (status={last_status}, err={last_err}, qlen={qlen}) log={log_text}"
            )

        # Duplicate redelivery of completed job1 must not change attempts or overwrite status
        sender_app.send_task(
            "app.worker.tasks.process_background_removal",
            args=[str(job1_id)],
            task_id=f"{job1_id}-dup",
            queue=TEST_QUEUE,
        )
        time.sleep(2.0)
        with PgSession() as db:
            row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job1_id))
            outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job1_id))
            assert row is not None and row.status == "completed" and row.attempts == 1
            assert outbox is not None and outbox.status == "delivered"

        proc1.terminate()
        proc1.wait(timeout=10)
        proc1 = None

        # 2. Hard worker process kill mid-inference + stale-processing recovery
        started_flag = tmp_path / "worker_started.flag"
        log2 = tmp_path / "worker2.log"
        proc2 = _spawn_test_worker(
            pg_url=pg_url,
            storage_root=storage_root,
            log_file=log2,
            sleep_seconds=30.0,
            started_flag=started_flag,
        )
        with PgSession() as db:
            job2, _ = stage_and_create_job(
                db,
                user_id=None,
                original_filename="fe25-crash.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )
            job2_id = job2.id
            dispatch_outbox_event_for_job(
                db,
                job2_id,
                publish_fn=lambda j, _r: sender_app.send_task(
                    "app.worker.tasks.process_background_removal",
                    args=[str(j.id)],
                    task_id=str(j.id),
                    queue=TEST_QUEUE,
                ),
            )

        wait_flag = time.monotonic() + 30.0
        while time.monotonic() < wait_flag and not started_flag.exists():
            time.sleep(0.25)
        assert started_flag.exists(), "Worker subprocess did not enter inference"

        proc2.kill()
        proc2.wait(timeout=10)
        proc2 = None

        with PgSession() as db:
            crashed_row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job2_id))
            assert crashed_row is not None and crashed_row.status == "processing" and crashed_row.attempts == 1
            crashed_row.started_at = datetime.now(timezone.utc) - timedelta(seconds=700)
            db.commit()

            recovered = recover_stale_processing_jobs(db, timeout_seconds=600)
            assert recovered == 1
            recovered_row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job2_id))
            assert recovered_row is not None and recovered_row.status == "failed"
    finally:
        for p in (proc1, proc2):
            if p is not None and p.poll() is None:
                p.kill()
                p.wait(timeout=5)
        celery_app.conf.broker_url = orig_broker
        celery_app.conf.result_backend = orig_backend
        redis_client.flushdb()
        engine.dispose()
