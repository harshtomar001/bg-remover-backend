"""FE-26 real InSPyReNet inference crash-stage and isolated Redis AOF restart tests."""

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
from celery import Celery
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.database import Base
from app.main import app as fastapi_app
from app.models.job_dispatch_outbox import JobDispatchOutbox
from app.models.processing_job import ProcessingJob
from app.services import image_storage_service, maintenance_gate
from app.services.job_service import (
    complete_claimed_job,
    recover_stale_processing_jobs,
    stage_and_create_job,
)
from app.services.outbox_service import dispatch_outbox_event_for_job

AOF_CONTAINER_NAME = "fe26_redis_aof_test"
AOF_REDIS_PORT = 16379
AOF_REDIS_URL = f"redis://127.0.0.1:{AOF_REDIS_PORT}/0"
AOF_QUEUE = "fe26_aof_queue"

INSPYRENET_REDIS_URL = "redis://127.0.0.1:6379/14"
INSPYRENET_QUEUE = "fe26_inspyrenet_queue"


def _make_png_bytes(size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=(40, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _docker_available() -> bool:
    try:
        res = subprocess.run(["docker", "info"], capture_output=True, timeout=10)
        return res.returncode == 0
    except Exception:
        return False


def _spawn_real_inspyrenet_worker(
    *,
    pg_url: str,
    storage_root: Path,
    redis_url: str,
    queue_name: str,
    log_file: Path,
    crash_stage: str | None = None,
    stage_flag: Path | None = None,
) -> subprocess.Popen:
    flag_str = str(stage_flag) if stage_flag is not None else ""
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
settings.WORKER_PRELOAD_MODEL = True

celery_app.conf.broker_url = {redis_url!r}
celery_app.conf.result_backend = {redis_url!r}
celery_app.conf.task_default_queue = {queue_name!r}

crash_stage = {crash_stage!r}
flag_path = {flag_str!r}

if crash_stage == "after_real_inference_before_save":
    orig_get = worker_tasks.get_or_load_model
    def _wrapped_get(name):
        model = orig_get(name)
        orig_rb = model.remove_background
        def _wrapped_rb(img):
            out = orig_rb(img)
            if flag_path:
                Path(flag_path).write_text("inference_done", encoding="utf-8")
            time.sleep(30.0)
            return out
        model.remove_background = _wrapped_rb
        return model
    worker_tasks.get_or_load_model = _wrapped_get
elif crash_stage == "after_save_before_db_commit":
    orig_save = worker_tasks.save_image
    def _wrapped_save(key, data, content_type="image/png"):
        res = orig_save(key, data, content_type=content_type)
        if flag_path:
            Path(flag_path).write_text("saved_to_storage", encoding="utf-8")
        time.sleep(30.0)
        return res
    worker_tasks.save_image = _wrapped_save

celery_app.worker_main(["worker", "--pool=solo", "-Q", {queue_name!r}, "--loglevel=INFO", "--without-gossip", "--without-mingle"])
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
    env["CELERY_BROKER_URL"] = redis_url
    env["CELERY_RESULT_BACKEND"] = redis_url
    env["WORKER_PRELOAD_MODEL"] = "true"
    env["WORKER_METRICS_ENABLED"] = "false"
    fh = open(log_file, "w", encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-c", runner],
        env=env,
        stdout=fh,
        stderr=subprocess.STDOUT,
    )


def test_isolated_redis_aof_container_restart_replays_queued_task(tmp_path, monkeypatch):
    pg_url = os.getenv("FE14_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("FE14_TEST_POSTGRES_URL not set; skipping isolated Redis AOF restart test")
    if not _docker_available():
        pytest.skip("Docker daemon not available; skipping isolated Redis AOF container restart test")

    redis_data_dir = tmp_path / "redis_aof_data"
    redis_data_dir.mkdir(parents=True, exist_ok=True)
    storage_root = tmp_path / "aof_storage"
    storage_root.mkdir(parents=True, exist_ok=True)

    subprocess.run(["docker", "rm", "-f", AOF_CONTAINER_NAME], capture_output=True)
    proc = None
    engine = create_engine(pg_url, future=True)
    try:
        run_res = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                AOF_CONTAINER_NAME,
                "-p",
                f"127.0.0.1:{AOF_REDIS_PORT}:6379",
                "-v",
                f"{redis_data_dir}:/data",
                "redis:7.4-alpine",
                "redis-server",
                "--appendonly",
                "yes",
            ],
            capture_output=True,
            text=True,
        )
        assert run_res.returncode == 0, run_res.stderr

        aof_redis = redis.Redis.from_url(AOF_REDIS_URL, decode_responses=True, socket_connect_timeout=2)
        for _ in range(30):
            try:
                if aof_redis.ping():
                    break
            except Exception:
                time.sleep(0.25)
        assert aof_redis.ping() is True
        assert aof_redis.config_get("appendonly")["appendonly"] == "yes"

        monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
        monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
        monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
        monkeypatch.setattr(maintenance_gate, "_get_redis_client", lambda: aof_redis)
        monkeypatch.setenv("CELERY_BROKER_URL", AOF_REDIS_URL)
        monkeypatch.setenv("CELERY_RESULT_BACKEND", AOF_REDIS_URL)

        Base.metadata.create_all(engine)
        PgSession = sessionmaker(bind=engine, expire_on_commit=False)

        sender_app = Celery("fe26_aof_sender", set_as_current=False)
        sender_app.conf.broker_url = AOF_REDIS_URL
        sender_app.conf.result_backend = AOF_REDIS_URL

        with PgSession() as db:
            job, _ = stage_and_create_job(
                db,
                user_id=None,
                original_filename="aof-replay.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )
            job_id = job.id
            dispatch_outbox_event_for_job(
                db,
                job_id,
                publish_fn=lambda j, _r: sender_app.send_task(
                    "app.worker.tasks.process_background_removal",
                    args=[str(j.id)],
                    task_id=str(j.id),
                    queue=AOF_QUEUE,
                ),
            )

        assert aof_redis.llen(AOF_QUEUE) == 1

        # Real container restart!
        restart_res = subprocess.run(["docker", "restart", AOF_CONTAINER_NAME], capture_output=True, text=True)
        assert restart_res.returncode == 0, restart_res.stderr
        for _ in range(30):
            try:
                if aof_redis.ping():
                    break
            except Exception:
                time.sleep(0.25)
        assert aof_redis.ping() is True
        assert aof_redis.llen(AOF_QUEUE) == 1

        # Start real worker after Redis restart and confirm AOF-replayed task completes
        proc = _spawn_real_inspyrenet_worker(
            pg_url=pg_url,
            storage_root=storage_root,
            redis_url=AOF_REDIS_URL,
            queue_name=AOF_QUEUE,
            log_file=tmp_path / "aof_worker.log",
        )
        deadline = time.monotonic() + 90.0
        completed = False
        while time.monotonic() < deadline:
            with PgSession() as db:
                row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
                if row is not None and row.status == "completed":
                    completed = True
                    break
            time.sleep(0.5)
        assert completed, "Worker did not complete AOF-replayed task after Redis container restart"
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        subprocess.run(["docker", "rm", "-f", AOF_CONTAINER_NAME], capture_output=True)
        engine.dispose()


def test_real_inspyrenet_crash_stages_and_storage_consistency(tmp_path, monkeypatch):
    pg_url = os.getenv("FE14_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("FE14_TEST_POSTGRES_URL not set; skipping real InSPyReNet crash test")

    redis_client = redis.Redis.from_url(INSPYRENET_REDIS_URL, decode_responses=True, socket_connect_timeout=2)
    try:
        redis_client.ping()
    except Exception:
        pytest.skip("Live Redis not available on 127.0.0.1:6379")

    redis_client.flushdb()
    storage_root = tmp_path / "inspyrenet_storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(maintenance_gate, "_get_redis_client", lambda: redis_client)
    monkeypatch.setenv("CELERY_BROKER_URL", INSPYRENET_REDIS_URL)
    monkeypatch.setenv("CELERY_RESULT_BACKEND", INSPYRENET_REDIS_URL)

    engine = create_engine(pg_url, future=True)
    Base.metadata.create_all(engine)
    PgSession = sessionmaker(bind=engine, expire_on_commit=False)

    sender_app = Celery("fe26_insp_sender", set_as_current=False)
    sender_app.conf.broker_url = INSPYRENET_REDIS_URL
    sender_app.conf.result_backend = INSPYRENET_REDIS_URL

    procs: list[subprocess.Popen] = []
    try:
        # Stage 1: Kill after real InSPyReNet inference before storage save
        flag1 = tmp_path / "stage1.flag"
        p1 = _spawn_real_inspyrenet_worker(
            pg_url=pg_url,
            storage_root=storage_root,
            redis_url=INSPYRENET_REDIS_URL,
            queue_name=INSPYRENET_QUEUE,
            log_file=tmp_path / "stage1.log",
            crash_stage="after_real_inference_before_save",
            stage_flag=flag1,
        )
        procs.append(p1)
        with PgSession() as db:
            job1, _ = stage_and_create_job(
                db,
                user_id=None,
                original_filename="stage1.png",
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
                    queue=INSPYRENET_QUEUE,
                ),
            )
        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline and not flag1.exists():
            time.sleep(0.25)
        assert flag1.exists(), "Real InSPyReNet inference did not reach stage1"
        p1.kill()
        p1.wait(timeout=5)
        assert not (storage_root / f"guests/{job1_id}/processed.png").exists()
        with PgSession() as db:
            r1 = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job1_id))
            assert r1 is not None and r1.status == "processing"
            r1.started_at = datetime.now(timezone.utc) - timedelta(seconds=700)
            db.commit()
            assert recover_stale_processing_jobs(db, timeout_seconds=600) == 1

        # Stage 2: Kill after storage save_image, before DB completion commit
        flag2 = tmp_path / "stage2.flag"
        p2 = _spawn_real_inspyrenet_worker(
            pg_url=pg_url,
            storage_root=storage_root,
            redis_url=INSPYRENET_REDIS_URL,
            queue_name=INSPYRENET_QUEUE,
            log_file=tmp_path / "stage2.log",
            crash_stage="after_save_before_db_commit",
            stage_flag=flag2,
        )
        procs.append(p2)
        with PgSession() as db:
            job2, tok2 = stage_and_create_job(
                db,
                user_id=None,
                original_filename="stage2.png",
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
                    queue=INSPYRENET_QUEUE,
                ),
            )
        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline and not flag2.exists():
            time.sleep(0.25)
        assert flag2.exists(), "Worker did not reach stage2 (after_save_before_db_commit)"
        p2.kill()
        p2.wait(timeout=5)
        assert (storage_root / f"guests/{job2_id}/processed.png").exists()

        # Uncommitted output must NOT be exposed to client while status=='processing'
        from app.db.database import get_db

        def _override_db():
            s = PgSession()
            try:
                yield s
            finally:
                s.close()

        fastapi_app.dependency_overrides[get_db] = _override_db
        try:
            with TestClient(fastapi_app) as client:
                res = client.get(f"/api/v1/jobs/{job2_id}/result", headers={"X-Job-Token": tok2 or ""})
                assert res.status_code in (404, 409)
        finally:
            fastapi_app.dependency_overrides.clear()

        with PgSession() as db:
            r2 = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job2_id))
            assert r2 is not None and r2.status == "processing"
            r2.started_at = datetime.now(timezone.utc) - timedelta(seconds=700)
            db.commit()
            assert recover_stale_processing_jobs(db, timeout_seconds=600) == 1
            assert (
                complete_claimed_job(
                    db,
                    job_id=job2_id,
                    claimed_attempt=1,
                    processed_storage_key=f"guests/{job2_id}/processed.png",
                )
                is False
            )
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)
        redis_client.flushdb()
        engine.dispose()
