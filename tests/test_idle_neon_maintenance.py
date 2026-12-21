import io
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from PIL import Image
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import metrics as metrics_mod
from app.core.config import settings
from app.db.database import Base
from app.models.processing_job import ProcessingJob
from app.models.user import User
from app.services import image_storage_service, maintenance_gate
from app.services.job_service import (
    mark_job_queued,
    reconcile_stale_queued_jobs,
    stage_and_create_job,
)
from app.worker import tasks as worker_tasks


class FakeRedisStore:
    def __init__(self):
        self.keys: dict[str, str] = {}

    def set(self, key: str, value: str) -> bool:
        self.keys[key] = value
        return True

    def get(self, key: str) -> str | None:
        return self.keys.get(key)

    def exists(self, key: str) -> int:
        return 1 if key in self.keys else 0

    def delete(self, key: str) -> int:
        return 1 if self.keys.pop(key, None) is not None else 0

    def eval(self, _script: str, numkeys: int, *keys_and_args: str) -> int:
        assert numkeys == 1
        key, expected = keys_and_args[0], keys_and_args[1]
        if self.keys.get(key) == expected:
            del self.keys[key]
            return 1
        return 0


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(40, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def idle_env(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "IDLE_MAINTENANCE_GATE_ENABLED", True)
    monkeypatch.setattr(settings, "IDLE_OUTBOX_SAFETY_AUDIT_INTERVAL_SECONDS", 0)

    fake_redis = FakeRedisStore()
    monkeypatch.setattr(maintenance_gate, "_get_redis_client", lambda: fake_redis)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(worker_tasks, "SessionLocal", SessionFactory)
    monkeypatch.setattr(metrics_mod, "SessionLocal", SessionFactory)

    yield SessionFactory, fake_redis

    Base.metadata.drop_all(engine)
    engine.dispose()


def test_idle_beat_tasks_and_metrics_make_zero_db_connections(idle_env, monkeypatch):
    _SessionFactory, fake_redis = idle_env
    fake_redis.set(maintenance_gate.GATE_INITIALIZED_KEY, "1")
    assert fake_redis.exists(maintenance_gate.WORK_PENDING_KEY) == 0

    db_spy = MagicMock(side_effect=AssertionError("SessionLocal should not be opened while idle"))
    monkeypatch.setattr(worker_tasks, "SessionLocal", db_spy)
    monkeypatch.setattr(metrics_mod, "SessionLocal", db_spy)

    assert worker_tasks.reconcile_stale_queued_jobs_task.run()["skipped_idle"] == 1
    assert worker_tasks.recover_stale_jobs_task.run()["skipped_idle"] == 1
    assert worker_tasks.cleanup_expired_guest_jobs_task.run()["skipped_idle"] == 1
    metrics_mod.collect_runtime_metrics()
    assert metrics_mod.JOBS_METRICS_STATE._value.get() == 0.0
    db_spy.assert_not_called()


def test_gate_fails_open_when_redis_is_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "IDLE_MAINTENANCE_GATE_ENABLED", True)
    monkeypatch.setattr(settings, "IDLE_OUTBOX_SAFETY_AUDIT_INTERVAL_SECONDS", 0)
    broken_redis = MagicMock()
    broken_redis.exists.side_effect = RedisConnectionError("redis down")
    monkeypatch.setattr(maintenance_gate, "_get_redis_client", lambda: broken_redis)

    assert maintenance_gate.should_run_maintenance_db_check() is True


def test_five_day_idle_simulation_zero_polling_and_recovery_after_resume(idle_env, monkeypatch):
    SessionFactory, fake_redis = idle_env
    db_open_count = 0

    def _counting_session():
        nonlocal db_open_count
        db_open_count += 1
        return SessionFactory()

    monkeypatch.setattr(worker_tasks, "SessionLocal", _counting_session)
    monkeypatch.setattr(metrics_mod, "SessionLocal", _counting_session)

    class FakeModel:
        def remove_background(self, img):
            return img.convert("RGBA")

    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _name: FakeModel())

    # Day 0: user submits a job -> gate turns ON -> worker completes -> Beat clears gate
    user_id = uuid.uuid4()
    with SessionFactory() as db:
        db.add(
            User(
                id=user_id,
                email=f"idle-{user_id}@example.com",
                name="Idle Test User",
                password_hash="hashed-password",
                is_active=True,
            )
        )
        db.commit()
        job, _ = stage_and_create_job(
            db,
            user_id=user_id,
            original_filename="day0.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )
        mark_job_queued(db, job, str(job.id))
        assert fake_redis.exists(maintenance_gate.WORK_PENDING_KEY) == 1

    assert worker_tasks.process_background_removal.run(str(job.id))["status"] == "completed"
    # First sweep sees 0 active/guest jobs and clears the Redis gate
    worker_tasks.reconcile_stale_queued_jobs_task.run()
    assert fake_redis.exists(maintenance_gate.WORK_PENDING_KEY) == 0

    # Simulate 5 consecutive idle days:
    # 7,200 x 60s reconcile ticks + 1,440 x 300s recover ticks + 480 x 900s cleanup ticks
    opens_before_idle = db_open_count
    for _ in range(7200):
        assert worker_tasks.reconcile_stale_queued_jobs_task.run()["skipped_idle"] == 1
    for _ in range(1440):
        assert worker_tasks.recover_stale_jobs_task.run()["skipped_idle"] == 1
    for _ in range(480):
        assert worker_tasks.cleanup_expired_guest_jobs_task.run()["skipped_idle"] == 1
    metrics_mod.collect_runtime_metrics()
    assert db_open_count == opens_before_idle

    # Day 5: new job arrives and its broker message is lost -> reconciler wakes & recovers it!
    with SessionFactory() as db:
        day5_job, _ = stage_and_create_job(
            db,
            user_id=user_id,
            original_filename="day5.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )
        mark_job_queued(db, day5_job, str(day5_job.id))
        # Backdate last_enqueued_at past grace interval to simulate lost broker message
        day5_job.last_enqueued_at = datetime.now(timezone.utc) - timedelta(seconds=300)
        day5_job.created_at = day5_job.last_enqueued_at
        db.commit()

        assert fake_redis.exists(maintenance_gate.WORK_PENDING_KEY) == 1
        republished: list[str] = []
        summary = reconcile_stale_queued_jobs(
            db,
            publish_fn=lambda j: republished.append(str(j.id)),
            grace_seconds=120,
        )
        assert summary["republished"] == 1
        assert republished == [str(day5_job.id)]

    # Worker processes recovered job
    assert worker_tasks.process_background_removal.run(str(day5_job.id))["status"] == "completed"
    with SessionFactory() as db:
        row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == day5_job.id))
        assert row is not None and row.status == "completed"


def test_maintenance_sweep_cannot_erase_concurrent_job_signal(idle_env):
    SessionFactory, fake_redis = idle_env
    maintenance_gate.mark_maintenance_work_pending()
    stale_token = maintenance_gate.capture_maintenance_gate_token()
    assert stale_token is not None

    # Simulate a concurrent upload setting a fresh work-pending token after sweep started
    maintenance_gate.mark_maintenance_work_pending()
    newer_token = fake_redis.get(maintenance_gate.WORK_PENDING_KEY)
    assert newer_token is not None and newer_token != stale_token

    with SessionFactory() as db:
        cleared = maintenance_gate.clear_maintenance_work_if_idle(db, expected_token=stale_token)

    assert cleared is False
    assert fake_redis.get(maintenance_gate.WORK_PENDING_KEY) == newer_token


def test_concurrent_maintenance_sweeps_are_idempotent(idle_env):
    SessionFactory, fake_redis = idle_env
    maintenance_gate.mark_maintenance_work_pending()
    token_a = maintenance_gate.capture_maintenance_gate_token()
    token_b = maintenance_gate.capture_maintenance_gate_token()
    assert token_a == token_b

    with SessionFactory() as db:
        assert maintenance_gate.clear_maintenance_work_if_idle(db, expected_token=token_a) is True
        assert maintenance_gate.clear_maintenance_work_if_idle(db, expected_token=token_b) is False
    assert fake_redis.exists(maintenance_gate.WORK_PENDING_KEY) == 0


def test_redis_restart_key_loss_triggers_single_recovery_sweep(idle_env, monkeypatch):
    SessionFactory, fake_redis = idle_env
    # Steady-state idle
    fake_redis.set(maintenance_gate.GATE_INITIALIZED_KEY, "1")
    assert maintenance_gate.should_run_maintenance_db_check() is False

    # Simulate Redis restart losing all keys while a stranded queued job exists in PostgreSQL
    with SessionFactory() as db:
        job, _ = stage_and_create_job(
            db,
            user_id=None,
            original_filename="stranded.png",
            image_bytes=_make_png_bytes(),
            content_type="image/png",
            model_name="inspyrenet",
        )
        mark_job_queued(db, job, str(job.id))
        job.last_enqueued_at = datetime.now(timezone.utc) - timedelta(seconds=300)
        job.created_at = job.last_enqueued_at
        db.commit()

    fake_redis.keys.clear()
    assert maintenance_gate.should_run_maintenance_db_check() is True

    republished: list[str] = []
    monkeypatch.setattr(
        worker_tasks.process_background_removal,
        "apply_async",
        lambda **kwargs: republished.append(kwargs["args"][0]),
    )
    summary = worker_tasks.reconcile_stale_queued_jobs_task.run()
    assert summary["republished"] == 1
    assert republished == [str(job.id)]

    # Once job finishes and expires/cleans up, gate re-initializes and goes back to idle skip
    with SessionFactory() as db:
        row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job.id))
        assert row is not None
        row.status = "completed"
        row.expires_at = None
        db.commit()
    worker_tasks.reconcile_stale_queued_jobs_task.run()
    assert fake_redis.exists(maintenance_gate.GATE_INITIALIZED_KEY) == 1
    assert worker_tasks.reconcile_stale_queued_jobs_task.run()["skipped_idle"] == 1


def test_worker_and_beat_startup_hooks_mark_gate(idle_env, monkeypatch):
    _SessionFactory, fake_redis = idle_env
    monkeypatch.setattr(settings, "WORKER_PRELOAD_MODEL", False)

    worker_tasks._log_worker_ready()
    assert fake_redis.exists(maintenance_gate.WORK_PENDING_KEY) == 1

    fake_redis.keys.clear()
    worker_tasks._mark_gate_on_beat_init()
    assert fake_redis.exists(maintenance_gate.WORK_PENDING_KEY) == 1


def test_metrics_distinguish_fresh_zero_skipped_idle_and_db_error(idle_env, monkeypatch):
    _SessionFactory, fake_redis = idle_env

    # 1. Fresh DB query with 0 jobs -> state=1.0, processing=0.0, timestamp > 0
    fake_redis.set(maintenance_gate.GATE_INITIALIZED_KEY, "1")
    fake_redis.set(maintenance_gate.WORK_PENDING_KEY, "tok-1")
    metrics_mod.collect_runtime_metrics()
    assert metrics_mod.JOBS_METRICS_STATE._value.get() == 1.0
    assert metrics_mod.JOBS_PROCESSING_CURRENT._value.get() == 0.0
    assert metrics_mod.JOBS_METRICS_LAST_SUCCESS_TIMESTAMP._value.get() > 0

    # 2. Idle skip preserves last-known value (simulated 2.0) and sets state=0.0
    metrics_mod.JOBS_PROCESSING_CURRENT.set(2.0)
    fake_redis.delete(maintenance_gate.WORK_PENDING_KEY)
    metrics_mod.collect_runtime_metrics()
    assert metrics_mod.JOBS_METRICS_STATE._value.get() == 0.0
    assert metrics_mod.JOBS_PROCESSING_CURRENT._value.get() == 2.0

    # 3. DB error sets state=-1.0 without overwriting gauge with 0.0
    fake_redis.set(maintenance_gate.WORK_PENDING_KEY, "tok-2")
    monkeypatch.setattr(
        metrics_mod,
        "SessionLocal",
        MagicMock(side_effect=RuntimeError("db down")),
    )
    metrics_mod.collect_runtime_metrics()
    assert metrics_mod.JOBS_METRICS_STATE._value.get() == -1.0
    assert metrics_mod.JOBS_PROCESSING_CURRENT._value.get() == 2.0


def test_health_does_not_query_db_while_ready_checks_dependencies(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main as main_mod

    db_spy = MagicMock(side_effect=AssertionError("/health must never open SessionLocal"))
    monkeypatch.setattr(main_mod, "SessionLocal", db_spy)

    with TestClient(main_mod.app) as client:
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json() == {"status": "healthy"}
    db_spy.assert_not_called()

    ready_calls = 0

    def _fake_db_ready(timeout_seconds: float = 2.0) -> str:
        nonlocal ready_calls
        ready_calls += 1
        return "ok"

    monkeypatch.setattr(main_mod, "_check_database_readiness", _fake_db_ready)
    with TestClient(main_mod.app) as client:
        client.get("/ready")
    assert ready_calls == 1
