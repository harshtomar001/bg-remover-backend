"""FE-24 delivery guarantees, lifecycle closure, and live PG/Redis concurrency tests."""

from __future__ import annotations

import io
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
import redis
from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import metrics as metrics_mod
from app.core.config import settings
from app.db.database import Base
from app.models.job_dispatch_outbox import JobDispatchOutbox
from app.models.processing_job import ProcessingJob
from app.services import image_storage_service, maintenance_gate
from app.services.job_service import (
    claim_queued_job_for_processing,
    cleanup_expired_guest_jobs,
    complete_claimed_job,
    recover_stale_processing_jobs,
    stage_and_create_job,
)
from app.services.outbox_service import (
    dispatch_outbox_event_for_job,
    dispatch_pending_outbox_events,
)
from app.worker import tasks as worker_tasks
from tests.test_idle_neon_maintenance import FakeRedisStore


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(60, 160, 220)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def delivery_env(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "IDLE_MAINTENANCE_GATE_ENABLED", True)
    monkeypatch.setattr(settings, "IDLE_OUTBOX_SAFETY_AUDIT_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(settings, "OUTBOX_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(settings, "OUTBOX_BACKOFF_BASE_SECONDS", 1)
    monkeypatch.setattr(settings, "OUTBOX_BACKOFF_MAX_SECONDS", 4)
    monkeypatch.setattr(settings, "QUEUED_JOB_RECONCILE_GRACE_SECONDS", 120)
    monkeypatch.setattr(settings, "STALE_JOB_TIMEOUT_SECONDS", 600)

    fake_redis = FakeRedisStore()
    fake_redis.set(maintenance_gate.GATE_INITIALIZED_KEY, "1")
    monkeypatch.setattr(maintenance_gate, "_get_redis_client", lambda: fake_redis)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(worker_tasks, "SessionLocal", SessionFactory)
    monkeypatch.setattr(metrics_mod, "SessionLocal", SessionFactory)

    yield SessionFactory, fake_redis

    Base.metadata.drop_all(engine)
    engine.dispose()


def test_delivered_outbox_with_lost_broker_message_is_recovered(delivery_env, monkeypatch):
    SessionFactory, _fake_redis = delivery_env
    now = datetime.now(timezone.utc)

    with SessionFactory() as db:
        job, _ = stage_and_create_job(
            db,
            user_id=None,
            original_filename="lost-msg.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )
        assert dispatch_outbox_event_for_job(db, job.id, publish_fn=lambda _j, _r: None, now=now) is True

        # Simulate broker message lost after outbox='delivered': job stays 'queued' past grace period
        outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job.id))
        refreshed_job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job.id))
        assert outbox is not None and outbox.status == "delivered"
        assert refreshed_job is not None and refreshed_job.status == "queued"
        refreshed_job.last_enqueued_at = now - timedelta(seconds=300)
        db.commit()

    republished: list[str] = []
    monkeypatch.setattr(
        worker_tasks.process_background_removal,
        "apply_async",
        lambda **kwargs: republished.append(kwargs["args"][0]),
    )
    summary = worker_tasks.reconcile_stale_queued_jobs_task.run()
    assert summary["republished"] == 1
    assert republished == [str(job.id)]

    # Outbox remains 'delivered' (not reset to 'pending') and worker completes the job
    class FakeModel:
        def remove_background(self, img):
            return img.convert("RGBA")

    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _name: FakeModel())
    assert worker_tasks.process_background_removal.run(str(job.id))["status"] == "completed"

    with SessionFactory() as db:
        final_outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job.id))
        final_job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job.id))
        assert final_outbox is not None and final_outbox.status == "delivered"
        assert final_job is not None and final_job.status == "completed"


def test_outbox_retry_exhaustion_marks_both_failed_and_never_reactivates(delivery_env):
    SessionFactory, _fake_redis = delivery_env
    now = datetime.now(timezone.utc)

    with SessionFactory() as db:
        job, _ = stage_and_create_job(
            db,
            user_id=None,
            original_filename="exhaust.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )

    # Exhaust max_attempts=3
    for idx in range(3):
        with SessionFactory() as db:
            res = dispatch_pending_outbox_events(
                db,
                publish_fn=MagicMock(side_effect=RuntimeError("broker permanently down")),
                now=now + timedelta(seconds=idx * 30),
            )
            if idx < 2:
                assert res["retry_scheduled"] == 1
            else:
                assert res["failed"] == 1

    with SessionFactory() as db:
        outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job.id))
        failed_job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job.id))
        assert outbox is not None and outbox.status == "failed"
        assert failed_job is not None and failed_job.status == "failed"

        # Repeated relay runs must never reactivate terminal failed outbox events
        publish_spy = MagicMock()
        res_after = dispatch_pending_outbox_events(
            db,
            publish_fn=publish_spy,
            now=now + timedelta(hours=1),
        )
        assert res_after["examined"] == 0
        publish_spy.assert_not_called()

    metrics_mod.collect_runtime_metrics()
    assert metrics_mod.OUTBOX_EVENTS_FAILED._value.get() == 1.0


def test_worker_crash_during_inference_and_duplicate_claim_guards(delivery_env):
    SessionFactory, _fake_redis = delivery_env
    now = datetime.now(timezone.utc)

    with SessionFactory() as db:
        job, _ = stage_and_create_job(
            db,
            user_id=None,
            original_filename="worker-crash.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )
        dispatch_outbox_event_for_job(db, job.id, publish_fn=lambda _j, _r: None, now=now)

        # Duplicate workers: only one wins claim
        attempt_1 = claim_queued_job_for_processing(db, job.id, now=now)
        attempt_2 = claim_queued_job_for_processing(db, job.id, now=now)
        assert attempt_1 == 1
        assert attempt_2 is None

        # Simulate worker crash mid-inference past STALE_JOB_TIMEOUT_SECONDS
        stale_job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job.id))
        assert stale_job is not None
        stale_job.started_at = now - timedelta(seconds=700)
        db.commit()

        recovered = recover_stale_processing_jobs(db, timeout_seconds=600)
        assert recovered == 1

        # Stale worker resuming after recovery cannot overwrite failed state
        assert (
            complete_claimed_job(
                db,
                job_id=job.id,
                claimed_attempt=1,
                processed_storage_key="guests/stale/processed.png",
                now=now,
            )
            is False
        )


def test_expired_guest_job_not_dispatched_and_cleanup_removes_outbox(delivery_env):
    SessionFactory, _fake_redis = delivery_env
    now = datetime.now(timezone.utc)

    with SessionFactory() as db:
        job, _ = stage_and_create_job(
            db,
            user_id=None,
            original_filename="expired-guest.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )
        row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job.id))
        assert row is not None
        row.expires_at = now - timedelta(minutes=5)
        db.commit()

        publish_spy = MagicMock()
        summary = dispatch_pending_outbox_events(db, publish_fn=publish_spy, now=now)
        assert summary["dispatched"] == 0
        publish_spy.assert_not_called()

        cleaned = cleanup_expired_guest_jobs(db)
        assert cleaned == 1
        assert db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job.id)) is None


def test_live_postgres_and_redis_concurrent_relay_and_lua_gate(tmp_path, monkeypatch):
    pg_url = os.getenv("FE14_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("FE14_TEST_POSTGRES_URL not set; skipping live PostgreSQL/Redis test")

    redis_client = redis.Redis(host="127.0.0.1", port=6379, db=0, decode_responses=True, socket_connect_timeout=2)
    try:
        redis_client.ping()
    except Exception:
        pytest.skip("Live Redis not available on 127.0.0.1:6379")

    storage_root = tmp_path / "pg_storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "IDLE_MAINTENANCE_GATE_ENABLED", True)
    monkeypatch.setattr(maintenance_gate, "_get_redis_client", lambda: redis_client)

    pg_engine = create_engine(pg_url, future=True)
    Base.metadata.create_all(pg_engine)
    PgSession = sessionmaker(bind=pg_engine, expire_on_commit=False)

    redis_client.delete(maintenance_gate.WORK_PENDING_KEY)
    redis_client.set(maintenance_gate.GATE_INITIALIZED_KEY, "1")

    try:
        with PgSession() as db:
            job, _ = stage_and_create_job(
                db,
                user_id=None,
                original_filename="live-pg.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )

        # Two concurrent relay threads racing to claim the same outbox row in live PostgreSQL
        published_ids: list[str] = []

        def _relay_worker(_idx: int) -> int:
            with PgSession() as session:
                res = dispatch_pending_outbox_events(
                    session,
                    publish_fn=lambda j, _r: published_ids.append(str(j.id)),
                )
                return res["dispatched"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            counts = list(pool.map(_relay_worker, [1, 2]))

        assert sum(counts) == 1
        assert published_ids == [str(job.id)]

        # Verify live Redis Lua compare-and-delete refuses stale token
        maintenance_gate.mark_maintenance_work_pending()
        stale_token = maintenance_gate.capture_maintenance_gate_token()
        maintenance_gate.mark_maintenance_work_pending()
        newer_token = redis_client.get(maintenance_gate.WORK_PENDING_KEY)
        assert stale_token is not None and newer_token is not None and stale_token != newer_token

        with PgSession() as db:
            assert maintenance_gate._compare_and_delete_work_key(redis_client, stale_token) is False
            assert redis_client.get(maintenance_gate.WORK_PENDING_KEY) == newer_token
            assert maintenance_gate._compare_and_delete_work_key(redis_client, newer_token) is True
            assert redis_client.exists(maintenance_gate.WORK_PENDING_KEY) == 0
    finally:
        redis_client.delete(maintenance_gate.WORK_PENDING_KEY)
        pg_engine.dispose()
