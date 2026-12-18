import io
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from celery.exceptions import Retry
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.database import Base
from app.models.processing_job import ProcessingJob
from app.models.user import User
from app.services import image_storage_service
from app.services.job_service import (
    SAFE_JOB_FAILURE_MESSAGE,
    claim_queued_job_for_processing,
    complete_claimed_job,
    fail_claimed_job,
    hash_job_token,
    reconcile_stale_queued_jobs,
    recover_stale_processing_jobs,
    requeue_claimed_job_for_retry,
)
from app.worker import tasks as worker_tasks
from app.worker.celery_app import celery_app


def _make_png_bytes(width: int = 8, height: int = 8) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(10, 140, 200)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def db_env(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)

    db_path = tmp_path / "reconcile_test.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(worker_tasks, "SessionLocal", SessionFactory)

    yield SessionFactory, storage_root

    Base.metadata.drop_all(engine)
    engine.dispose()


def _create_user(db, email: str = "reconcile@example.com") -> User:
    user = User(
        id=uuid.uuid4(),
        name="Reconcile User",
        email=email,
        password_hash="argon2-placeholder",
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _create_job(
    db,
    *,
    user_id: uuid.UUID | None = None,
    guest_token: str | None = None,
    status: str = "queued",
    attempts: int = 0,
    last_enqueued_at: datetime | None = None,
    started_at: datetime | None = None,
    expires_at: datetime | None = None,
    created_at: datetime | None = None,
) -> ProcessingJob:
    job_id = uuid.uuid4()
    if user_id is None and guest_token is None:
        guest_token = "guest-secret-token"
    input_key = f"guests/{job_id}/original.png" if user_id is None else f"jobs/{user_id}/{job_id}/original.png"
    image_storage_service.save_image(input_key, _make_png_bytes(), content_type="image/png")

    job = ProcessingJob(
        id=job_id,
        user_id=user_id,
        access_token_hash=hash_job_token(guest_token) if user_id is None else None,
        original_filename="sample.png",
        content_type="image/png",
        size_bytes=128,
        input_storage_key=input_key,
        model_name="inspyrenet",
        status=status,
        attempts=attempts,
        celery_task_id=str(job_id),
        last_enqueued_at=last_enqueued_at,
        started_at=started_at,
        expires_at=expires_at,
    )
    if created_at is not None:
        job.created_at = created_at
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


# --------------------------------------------------
# Test Group 1: Basic queued recovery
# --------------------------------------------------


def test_stale_queued_job_is_republished_and_not_immediately_republished_again(db_env):
    SessionFactory, _ = db_env
    now = datetime.now(timezone.utc)
    stale_time = now - timedelta(seconds=300)

    with SessionFactory() as db:
        job = _create_job(db, status="queued", last_enqueued_at=stale_time, created_at=stale_time)
        published_ids: list[uuid.UUID] = []

        summary = reconcile_stale_queued_jobs(
            db,
            publish_fn=lambda j: published_ids.append(j.id),
            grace_seconds=120,
            now=now,
        )
        assert summary == {"examined": 1, "eligible": 1, "republished": 1, "publish_failed": 0, "skipped": 0}
        assert published_ids == [job.id]

        db.refresh(job)
        assert job.status == "queued"
        assert job.last_enqueued_at is not None
        assert job.last_enqueued_at.replace(tzinfo=timezone.utc) >= now

        # Immediate second run must NOT republish the same job
        second = reconcile_stale_queued_jobs(
            db,
            publish_fn=lambda j: published_ids.append(j.id),
            grace_seconds=120,
            now=now + timedelta(seconds=10),
        )
        assert second == {"examined": 0, "eligible": 0, "republished": 0, "publish_failed": 0, "skipped": 0}
        assert published_ids == [job.id]


# --------------------------------------------------
# Test Group 2: Fresh queued jobs
# --------------------------------------------------


def test_fresh_queued_job_waits_for_grace_interval(db_env):
    SessionFactory, _ = db_env
    t0 = datetime.now(timezone.utc)

    with SessionFactory() as db:
        job = _create_job(db, status="queued", last_enqueued_at=t0, created_at=t0)
        published: list[uuid.UUID] = []

        early = reconcile_stale_queued_jobs(
            db,
            publish_fn=lambda j: published.append(j.id),
            grace_seconds=120,
            now=t0 + timedelta(seconds=60),
        )
        assert early["republished"] == 0
        assert published == []

        later = reconcile_stale_queued_jobs(
            db,
            publish_fn=lambda j: published.append(j.id),
            grace_seconds=120,
            now=t0 + timedelta(seconds=121),
        )
        assert later["republished"] == 1
        assert published == [job.id]


# --------------------------------------------------
# Test Group 3: Broker failures
# --------------------------------------------------


@pytest.mark.parametrize("exc", [ConnectionError("broker down"), TimeoutError("publish timeout"), RuntimeError("ambiguous")])
def test_broker_failure_keeps_job_queued_and_recovers_later(db_env, exc):
    SessionFactory, _ = db_env
    t0 = datetime.now(timezone.utc)
    stale = t0 - timedelta(seconds=300)

    with SessionFactory() as db:
        job = _create_job(db, status="queued", last_enqueued_at=stale, created_at=stale)

        def _fail_publish(_job):
            raise exc

        failed_summary = reconcile_stale_queued_jobs(db, publish_fn=_fail_publish, grace_seconds=120, now=t0)
        assert failed_summary["publish_failed"] == 1
        assert failed_summary["republished"] == 0

        db.refresh(job)
        assert job.status == "queued"

        # Once broker recovers and grace window passes, reconciler republishes
        recovered_ids: list[uuid.UUID] = []
        ok_summary = reconcile_stale_queued_jobs(
            db,
            publish_fn=lambda j: recovered_ids.append(j.id),
            grace_seconds=120,
            now=t0 + timedelta(seconds=125),
        )
        assert ok_summary["republished"] == 1
        assert recovered_ids == [job.id]


# --------------------------------------------------
# Test Group 4: Atomic claims & duplicate delivery
# --------------------------------------------------


def test_atomic_claim_and_duplicate_delivery_no_op(db_env, monkeypatch):
    SessionFactory, _ = db_env
    infer_calls = 0

    class FakeModel:
        def remove_background(self, image):
            nonlocal infer_calls
            infer_calls += 1
            return image.convert("RGBA")

    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _name: FakeModel())

    with SessionFactory() as db:
        queued_job = _create_job(db, status="queued")
        completed_job = _create_job(db, status="completed", attempts=1)
        failed_job = _create_job(db, status="failed", attempts=2)
        expired_job = _create_job(
            db,
            status="queued",
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )

    res1 = worker_tasks.process_background_removal.run(str(queued_job.id))
    assert res1["status"] == "completed"
    assert infer_calls == 1

    # Duplicate delivery on completed job
    res_dup = worker_tasks.process_background_removal.run(str(queued_job.id))
    assert res_dup["status"] == "completed"
    assert infer_calls == 1

    # Already completed, terminal failed, and expired jobs must not run inference
    assert worker_tasks.process_background_removal.run(str(completed_job.id))["status"] == "completed"
    assert worker_tasks.process_background_removal.run(str(failed_job.id))["status"] == "skipped"
    assert worker_tasks.process_background_removal.run(str(expired_job.id))["status"] == "skipped"
    assert infer_calls == 1


# --------------------------------------------------
# Test Group 5: Concurrent independent DB session claims
# --------------------------------------------------


def test_concurrent_worker_claims_allow_only_one_winner(db_env):
    SessionFactory, _ = db_env
    with SessionFactory() as db:
        job = _create_job(db, status="queued")
        job_id = job.id

    barrier = threading.Barrier(2)
    results: list[int | None] = []
    lock = threading.Lock()

    def _attempt_claim():
        with SessionFactory() as session:
            barrier.wait(timeout=5)
            claimed = claim_queued_job_for_processing(session, job_id)
            with lock:
                results.append(claimed)

    t1 = threading.Thread(target=_attempt_claim)
    t2 = threading.Thread(target=_attempt_claim)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(x for x in results if x is not None) == [1]
    assert results.count(None) == 1


# --------------------------------------------------
# Test Group 6: Reconciler / worker race
# --------------------------------------------------


def test_reconciler_worker_race_never_runs_duplicate_inference(db_env, monkeypatch):
    SessionFactory, _ = db_env
    infer_calls = 0

    class FakeModel:
        def remove_background(self, image):
            nonlocal infer_calls
            infer_calls += 1
            return image.convert("RGBA")

    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _name: FakeModel())

    now = datetime.now(timezone.utc)
    stale = now - timedelta(seconds=300)
    with SessionFactory() as db:
        job = _create_job(db, status="queued", last_enqueued_at=stale, created_at=stale)
        republished: list[str] = []

        # Original message arrives and worker processes it while/after reconciler runs
        reconcile_stale_queued_jobs(
            db,
            publish_fn=lambda j: republished.append(str(j.id)),
            grace_seconds=120,
            now=now,
        )
        assert republished == [str(job.id)]

    first = worker_tasks.process_background_removal.run(str(job.id))
    duplicate = worker_tasks.process_background_removal.run(str(job.id))
    assert first["status"] == "completed"
    assert duplicate["status"] == "completed"
    assert infer_calls == 1


# --------------------------------------------------
# Test Group 7: Worker crash & stale-worker fencing
# --------------------------------------------------


def test_stale_worker_cannot_overwrite_recovered_or_newer_attempt(db_env):
    SessionFactory, _ = db_env
    now = datetime.now(timezone.utc)

    with SessionFactory() as db:
        job = _create_job(db, status="queued")
        attempt1 = claim_queued_job_for_processing(db, job.id, now=now - timedelta(seconds=700))
        assert attempt1 == 1

        # Stale-processing recovery marks it failed while worker 1 was stalled
        recovered = recover_stale_processing_jobs(db, timeout_seconds=600)
        assert recovered == 1

        # Stale worker 1 wakes up and tries to complete, fail, or retry -> all fenced out!
        assert complete_claimed_job(
            db,
            job_id=job.id,
            claimed_attempt=1,
            processed_storage_key=f"guests/{job.id}/processed.png",
        ) is False
        assert fail_claimed_job(db, job_id=job.id, claimed_attempt=1, message="stale") is False
        assert requeue_claimed_job_for_retry(db, job_id=job.id, claimed_attempt=1) is False

        db.refresh(job)
        assert job.status == "failed"
        assert job.error_message == SAFE_JOB_FAILURE_MESSAGE
        assert job.processed_storage_key is None


# --------------------------------------------------
# Test Group 8: Retry & failure semantics
# --------------------------------------------------


def test_transient_retry_requeues_and_permanent_failure_is_terminal(db_env, monkeypatch):
    SessionFactory, _ = db_env

    class FlakyModel:
        def remove_background(self, _image):
            raise ConnectionError("transient inference error")

    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _name: FlakyModel())
    monkeypatch.setattr(worker_tasks.process_background_removal, "retry", MagicMock(side_effect=Retry("retrying")))

    with SessionFactory() as db:
        job = _create_job(db, status="queued")
        job_id = job.id

    with pytest.raises(Retry):
        worker_tasks.process_background_removal.run(str(job_id))

    with SessionFactory() as db:
        refreshed = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        assert refreshed is not None
        assert refreshed.status == "queued"
        assert refreshed.attempts == 1
        assert refreshed.last_enqueued_at is not None


def test_permanent_failure_is_terminal_and_never_reconciled(db_env, monkeypatch):
    SessionFactory, _ = db_env

    class BadInputModel:
        def remove_background(self, _image):
            raise ValueError("corrupt payload")

    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _name: BadInputModel())

    with SessionFactory() as db:
        job = _create_job(db, status="queued")
        job_id = job.id

    res = worker_tasks.process_background_removal.run(str(job_id))
    assert res["status"] == "failed"

    with SessionFactory() as db:
        refreshed = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        assert refreshed is not None
        assert refreshed.status == "failed"
        summary = reconcile_stale_queued_jobs(
            db,
            publish_fn=lambda _j: None,
            grace_seconds=0,
            now=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        assert summary["republished"] == 0


# --------------------------------------------------
# Test Group 9: Security, ownership & log redaction
# --------------------------------------------------


def test_reconciliation_preserves_ownership_and_never_logs_tokens(db_env, caplog):
    SessionFactory, _ = db_env
    now = datetime.now(timezone.utc)
    stale = now - timedelta(seconds=300)
    secret_guest_token = "super-secret-guest-token-12345"

    with SessionFactory() as db:
        owner = _create_user(db)
        auth_job = _create_job(db, user_id=owner.id, status="queued", last_enqueued_at=stale, created_at=stale)
        guest_job = _create_job(
            db,
            guest_token=secret_guest_token,
            status="queued",
            last_enqueued_at=stale,
            created_at=stale,
        )
        original_hash = guest_job.access_token_hash

        with caplog.at_level(logging.INFO):
            summary = reconcile_stale_queued_jobs(
                db,
                publish_fn=lambda _j: None,
                grace_seconds=120,
                now=now,
            )
        assert summary["republished"] == 2

        db.refresh(auth_job)
        db.refresh(guest_job)
        assert auth_job.user_id == owner.id
        assert guest_job.access_token_hash == original_hash
        assert secret_guest_token not in caplog.text


# --------------------------------------------------
# Test Group 10: Maintenance, Beat & bounded batch
# --------------------------------------------------


def test_reconcile_task_registered_in_beat_and_respects_batch_limit(db_env, monkeypatch):
    assert "app.worker.tasks.reconcile_stale_queued_jobs_task" in celery_app.tasks
    schedule = celery_app.conf.beat_schedule
    assert "reconcile-stale-queued-jobs" in schedule
    assert schedule["reconcile-stale-queued-jobs"]["task"] == "app.worker.tasks.reconcile_stale_queued_jobs_task"
    assert schedule["reconcile-stale-queued-jobs"]["schedule"] == float(
        settings.QUEUED_JOB_RECONCILE_INTERVAL_SECONDS
    )

    SessionFactory, _ = db_env
    now = datetime.now(timezone.utc)
    stale = now - timedelta(seconds=300)
    with SessionFactory() as db:
        for _ in range(5):
            _create_job(db, status="queued", last_enqueued_at=stale, created_at=stale)

        published: list[uuid.UUID] = []
        summary = reconcile_stale_queued_jobs(
            db,
            publish_fn=lambda j: published.append(j.id),
            grace_seconds=120,
            batch_size=2,
            now=now,
        )
        assert summary["examined"] == 2
        assert summary["republished"] == 2
        assert len(published) == 2

    # Session lifecycle: rollback and close on DB error
    mock_db = MagicMock()
    monkeypatch.setattr(worker_tasks, "SessionLocal", lambda: mock_db)
    monkeypatch.setattr(
        worker_tasks,
        "reconcile_stale_queued_jobs",
        MagicMock(side_effect=RuntimeError("db failure")),
    )
    with pytest.raises(RuntimeError, match="db failure"):
        worker_tasks.reconcile_stale_queued_jobs_task.run()
    mock_db.rollback.assert_called_once()
    mock_db.close.assert_called_once()
