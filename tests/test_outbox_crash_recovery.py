"""Deterministic failure-injection, concurrency, and recovery tests for FE-23 transactional outbox."""

from __future__ import annotations

import io
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from PIL import Image
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import metrics as metrics_mod
from app.core.config import settings
from app.db.database import Base
from app.models.job_dispatch_outbox import JobDispatchOutbox
from app.models.processing_job import ProcessingJob
from app.models.user import User
from app.services import image_storage_service, maintenance_gate
from app.services.job_service import (
    cleanup_expired_guest_jobs,
    stage_and_create_job,
)
from app.services.user_service import delete_user_account
from app.services.outbox_service import (
    dispatch_outbox_event_for_job,
    dispatch_pending_outbox_events,
)
from app.worker import tasks as worker_tasks
from tests.test_idle_neon_maintenance import FakeRedisStore


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(20, 140, 220)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def outbox_env(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "IDLE_MAINTENANCE_GATE_ENABLED", True)
    monkeypatch.setattr(settings, "IDLE_OUTBOX_SAFETY_AUDIT_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(settings, "OUTBOX_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(settings, "OUTBOX_BACKOFF_BASE_SECONDS", 10)
    monkeypatch.setattr(settings, "OUTBOX_BACKOFF_MAX_SECONDS", 60)
    monkeypatch.setattr(settings, "OUTBOX_CLAIM_TIMEOUT_SECONDS", 60)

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


def test_job_and_outbox_commit_atomically_and_rollback_leaves_neither(outbox_env, monkeypatch):
    SessionFactory, _fake_redis = outbox_env

    with SessionFactory() as db:
        job, _ = stage_and_create_job(
            db,
            user_id=None,
            original_filename="atomic.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
            request_id="req-atomic-1",
        )
        outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job.id))
        assert outbox is not None
        assert outbox.status == "pending"
        assert outbox.request_id == "req-atomic-1"

    # Simulate DB commit failure -> neither job nor outbox row persists
    with SessionFactory() as db:
        monkeypatch.setattr(db, "commit", MagicMock(side_effect=RuntimeError("db commit failed")))
        with pytest.raises(RuntimeError, match="db commit failed"):
            stage_and_create_job(
                db,
                user_id=None,
                original_filename="rollback.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )

    with SessionFactory() as db:
        jobs = db.scalars(select(ProcessingJob)).all()
        outboxes = db.scalars(select(JobDispatchOutbox)).all()
        assert len(jobs) == 1
        assert len(outboxes) == 1


def test_api_crash_before_redis_signal_recovered_by_bounded_safety_audit(outbox_env, monkeypatch):
    SessionFactory, fake_redis = outbox_env
    # Enable 1-hour bounded safety audit
    monkeypatch.setattr(settings, "IDLE_OUTBOX_SAFETY_AUDIT_INTERVAL_SECONDS", 3600)
    fake_redis.set(maintenance_gate.LAST_AUDIT_TS_KEY, str(int(time.time())))

    # Simulate API committing job + outbox, then crashing BEFORE mark_maintenance_work_pending()
    monkeypatch.setattr("app.services.job_service.mark_maintenance_work_pending", lambda: None)
    with SessionFactory() as db:
        job, _ = stage_and_create_job(
            db,
            user_id=None,
            original_filename="crashed-api.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
            request_id="req-crash-1",
        )
    assert fake_redis.exists(maintenance_gate.WORK_PENDING_KEY) == 0

    # Before 3600s elapsed, Beat skips DB
    assert worker_tasks.reconcile_stale_queued_jobs_task.run()["skipped_idle"] == 1

    # Once 3600s elapses, bounded safety audit triggers and dispatches the stranded outbox event!
    fake_redis.set(maintenance_gate.LAST_AUDIT_TS_KEY, str(int(time.time()) - 3601))
    published: list[str] = []
    monkeypatch.setattr(
        worker_tasks.process_background_removal,
        "apply_async",
        lambda **kwargs: published.append(kwargs["args"][0]),
    )
    summary = worker_tasks.reconcile_stale_queued_jobs_task.run()
    assert summary["outbox_dispatched"] == 1
    assert published == [str(job.id)]

    with SessionFactory() as db:
        refreshed_job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job.id))
        refreshed_outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job.id))
        assert refreshed_job is not None and refreshed_job.status == "queued"
        assert refreshed_outbox is not None and refreshed_outbox.status == "delivered"


def test_relay_crash_after_claim_and_broker_retry_backoff(outbox_env):
    SessionFactory, _fake_redis = outbox_env

    with SessionFactory() as db:
        job, _ = stage_and_create_job(
            db,
            user_id=None,
            original_filename="retry.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )

    now = datetime.now(timezone.utc) + timedelta(seconds=1)

    # 1. Transient broker failure schedules backoff retry
    with SessionFactory() as db:
        res1 = dispatch_pending_outbox_events(
            db,
            publish_fn=MagicMock(side_effect=RuntimeError("broker down")),
            now=now,
        )
        assert res1["retry_scheduled"] == 1
        outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job.id))
        assert outbox is not None
        assert outbox.status == "pending"
        assert outbox.attempts == 1
        assert outbox.last_error == "RuntimeError"

        # Not yet due before backoff expires
        res_early = dispatch_pending_outbox_events(db, publish_fn=MagicMock(), now=now + timedelta(seconds=5))
        assert res_early["examined"] == 0

    # 2. Simulate relay crash mid-dispatch (stuck in 'dispatching' past claim timeout)
    with SessionFactory() as db:
        outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job.id))
        assert outbox is not None
        outbox.status = "dispatching"
        outbox.claimed_at = now - timedelta(seconds=120)
        db.commit()

        dispatched_ids: list[str] = []
        res2 = dispatch_pending_outbox_events(
            db,
            publish_fn=lambda j, _rid: dispatched_ids.append(str(j.id)),
            now=now,
        )
        assert res2["dispatched"] == 1
        assert dispatched_ids == [str(job.id)]
        outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job.id))
        assert outbox is not None and outbox.status == "delivered"


def test_concurrent_relay_claim_and_delivered_never_resets(outbox_env):
    SessionFactory, _fake_redis = outbox_env
    with SessionFactory() as db:
        job, _ = stage_and_create_job(
            db,
            user_id=None,
            original_filename="concurrent.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )

    # First relay claims and delivers
    with SessionFactory() as db1:
        assert dispatch_outbox_event_for_job(db1, job.id, publish_fn=lambda _j, _r: None) is True
    # Second concurrent attempt sees delivered and returns False without re-publishing
    with SessionFactory() as db2:
        publish_spy = MagicMock()
        assert dispatch_outbox_event_for_job(db2, job.id, publish_fn=publish_spy) is False
        publish_spy.assert_not_called()


def test_gate_cannot_clear_while_outbox_pending(outbox_env):
    SessionFactory, fake_redis = outbox_env
    with SessionFactory() as db:
        job, _ = stage_and_create_job(
            db,
            user_id=None,
            original_filename="gate-hold.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )
        # Even if job status were somehow non-active, pending outbox holds gate
        job.status = "completed"
        job.expires_at = None
        db.commit()
        token = maintenance_gate.capture_maintenance_gate_token()
        assert maintenance_gate.clear_maintenance_work_if_idle(db, expected_token=token) is False
        assert fake_redis.exists(maintenance_gate.WORK_PENDING_KEY) == 1


def test_account_deletion_cascades_outbox_and_prevents_dispatch(outbox_env):
    SessionFactory, _fake_redis = outbox_env
    user_id = uuid.uuid4()
    with SessionFactory() as db:
        user = User(
            id=user_id,
            email=f"del-{user_id}@example.com",
            name="Delete Test User",
            password_hash="hashed",
            is_active=True,
        )
        db.add(user)
        db.commit()
        job, _ = stage_and_create_job(
            db,
            user_id=user_id,
            original_filename="user-del.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )
        job_id = job.id
        delete_user_account(db, user)
        db.expire_all()

        outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job_id))
        assert outbox is None
        publish_spy = MagicMock()
        summary = dispatch_pending_outbox_events(db, publish_fn=publish_spy)
        assert summary["examined"] == 0
        publish_spy.assert_not_called()


def test_startup_hooks_survive_redis_outage_and_outbox_metrics_report_accurately(outbox_env, monkeypatch):
    SessionFactory, fake_redis = outbox_env
    monkeypatch.setattr(settings, "WORKER_PRELOAD_MODEL", False)

    # Redis down during worker/beat startup hooks must not raise
    broken_redis = MagicMock()
    broken_redis.set.side_effect = RedisConnectionError("redis down")
    monkeypatch.setattr(maintenance_gate, "_get_redis_client", lambda: broken_redis)
    worker_tasks._log_worker_ready()
    worker_tasks._mark_gate_on_beat_init()

    # Restore fake redis and verify outbox metrics accuracy
    monkeypatch.setattr(maintenance_gate, "_get_redis_client", lambda: fake_redis)
    with SessionFactory() as db:
        stage_and_create_job(
            db,
            user_id=None,
            original_filename="metrics.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )
    metrics_mod.collect_runtime_metrics()
    assert metrics_mod.JOBS_METRICS_STATE._value.get() == 1.0
    assert metrics_mod.OUTBOX_EVENTS_PENDING._value.get() == 1.0
    assert metrics_mod.OUTBOX_OLDEST_PENDING_AGE_SECONDS._value.get() >= 0.0

    # Idle skip preserves last known outbox gauge and marks state=0.0
    fake_redis.delete(maintenance_gate.WORK_PENDING_KEY)
    metrics_mod.collect_runtime_metrics()
    assert metrics_mod.JOBS_METRICS_STATE._value.get() == 0.0
    assert metrics_mod.OUTBOX_EVENTS_PENDING._value.get() == 1.0
