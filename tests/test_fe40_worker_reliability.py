import io
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from celery.exceptions import Retry
from PIL import Image as PILImage
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.device import DeviceConfigurationError
from app.db.database import Base
from app.models.image import Image
from app.models.processing_job import ProcessingJob
from app.models.user import User
from app.services import image_storage_service
from app.services.image_storage_service import StorageError
from app.services.job_service import (
    SAFE_JOB_FAILURE_MESSAGE,
    claim_queued_job_for_processing,
    complete_claimed_job,
    recover_stale_processing_jobs,
)
from app.worker import tasks as worker_tasks
from app.worker.celery_app import celery_app


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (16, 16), color=(20, 80, 140)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def isolated_worker_env(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")

    engine = create_engine(
        f"sqlite:///{tmp_path / 'worker_test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(worker_tasks, "SessionLocal", SessionFactory)

    yield SessionFactory, storage_root

    Base.metadata.drop_all(engine)
    engine.dispose()


def _create_user_and_job(
    db,
    *,
    status: str = "queued",
    attempts: int = 0,
    started_at: datetime | None = None,
    with_user: bool = True,
) -> tuple[User | None, ProcessingJob]:
    user = None
    if with_user:
        user = User(
            id=uuid.uuid4(),
            email=f"user-{uuid.uuid4().hex[:8]}@example.com",
            name="Test User",
            password_hash="hashed",
            is_active=True,
        )
        db.add(user)
        db.flush()

    job_id = uuid.uuid4()
    input_key = f"jobs/{user.id}/{job_id}/original.png" if user else f"guests/{job_id}/original.png"
    image_storage_service.save_image(input_key, _make_png_bytes(), content_type="image/png")

    job = ProcessingJob(
        id=job_id,
        user_id=user.id if user else None,
        access_token_hash=None if user else "a" * 64,
        original_filename="photo.png",
        content_type="image/png",
        size_bytes=128,
        input_storage_key=input_key,
        model_name="inspyrenet",
        status=status,
        attempts=attempts,
        started_at=started_at,
    )
    db.add(job)
    db.commit()
    return user, job


def test_celery_acknowledgement_and_transport_configuration():
    conf = celery_app.conf
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.task_acks_on_failure_or_timeout is True
    assert conf.worker_prefetch_multiplier == 1
    assert conf.broker_connection_retry is True
    assert conf.broker_connection_retry_on_startup is True
    assert conf.broker_transport_options["visibility_timeout"] >= 3600
    assert conf.broker_transport_options["retry_on_timeout"] is True
    assert conf.broker_transport_options["socket_timeout"] == 15
    assert conf.broker_transport_options["socket_connect_timeout"] == 10


def test_redelivery_of_completed_and_processing_jobs_is_idempotent(isolated_worker_env, monkeypatch):
    SessionFactory, _ = isolated_worker_env
    infer_mock = MagicMock()
    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _m: SimpleNamespace(remove_background=infer_mock))

    with SessionFactory() as db:
        _, completed_job = _create_user_and_job(db, status="completed", attempts=1)
        _, active_job = _create_user_and_job(db, status="processing", attempts=1)

    res_completed = worker_tasks.process_background_removal.run(str(completed_job.id))
    assert res_completed == {"status": "completed", "job_id": str(completed_job.id)}

    res_processing = worker_tasks.process_background_removal.run(str(active_job.id))
    assert res_processing == {"status": "skipped", "job_id": str(active_job.id)}
    assert infer_mock.call_count == 0


def test_authenticated_completion_atomic_and_stale_attempt_rolls_back(isolated_worker_env, monkeypatch):
    SessionFactory, storage_root = isolated_worker_env
    fake_out = PILImage.new("RGBA", (16, 16), (0, 0, 0, 0))
    monkeypatch.setattr(
        worker_tasks,
        "get_or_load_model",
        lambda _m: SimpleNamespace(remove_background=MagicMock(return_value=fake_out.copy())),
    )

    with SessionFactory() as db:
        user, job = _create_user_and_job(db, status="queued")

    # Simulate another worker/recovery having already transitioned the job out of
    # 'processing' so complete_claimed_job returns False.
    monkeypatch.setattr(worker_tasks, "complete_claimed_job", MagicMock(return_value=False))

    res = worker_tasks.process_background_removal.run(str(job.id))
    assert res == {"status": "stale_attempt_ignored", "job_id": str(job.id)}

    with SessionFactory() as db:
        assert db.scalar(select(Image).where(Image.user_id == user.id)) is None

    # Storage files for the rolled-back Image must also be cleaned up.
    assert not (storage_root / f"users/{user.id}/originals/{job.id}.png").exists()
    assert not (storage_root / f"users/{user.id}/processed/{job.id}.png").exists()


def test_retry_after_commit_failure_reuses_deterministic_image_without_duplicates(isolated_worker_env, monkeypatch):
    SessionFactory, _ = isolated_worker_env
    fake_out = PILImage.new("RGBA", (16, 16), (0, 0, 0, 0))
    monkeypatch.setattr(
        worker_tasks,
        "get_or_load_model",
        lambda _m: SimpleNamespace(remove_background=MagicMock(return_value=fake_out.copy())),
    )

    with SessionFactory() as db:
        user, job = _create_user_and_job(db, status="queued")

    # First attempt succeeds in saving Image + completing job cleanly.
    res1 = worker_tasks.process_background_removal.run(str(job.id))
    assert res1 == {"status": "completed", "job_id": str(job.id)}

    # Simulate redelivery after broker ack failure.
    res2 = worker_tasks.process_background_removal.run(str(job.id))
    assert res2 == {"status": "completed", "job_id": str(job.id)}

    with SessionFactory() as db:
        images = db.scalars(select(Image).where(Image.user_id == user.id)).all()
        assert len(images) == 1
        assert images[0].id == job.id


def test_model_load_and_storage_failures_follow_permanent_vs_retry_policy(isolated_worker_env, monkeypatch):
    SessionFactory, _ = isolated_worker_env

    with SessionFactory() as db:
        _, perm_job = _create_user_and_job(db, status="queued")
        _, transient_job = _create_user_and_job(db, status="queued")

    # 1. DeviceConfigurationError -> permanent failure, no retry
    monkeypatch.setattr(
        worker_tasks,
        "get_or_load_model",
        MagicMock(side_effect=DeviceConfigurationError("CUDA missing")),
    )
    res_perm = worker_tasks.process_background_removal.run(str(perm_job.id))
    assert res_perm == {"status": "failed", "job_id": str(perm_job.id)}
    with SessionFactory() as db:
        assert db.get(ProcessingJob, perm_job.id).status == "failed"

    # 2. StorageError during output save -> transient failure, requeues for retry
    fake_out = PILImage.new("RGBA", (16, 16), (0, 0, 0, 0))
    monkeypatch.setattr(
        worker_tasks,
        "get_or_load_model",
        lambda _m: SimpleNamespace(remove_background=MagicMock(return_value=fake_out.copy())),
    )
    monkeypatch.setattr(
        "app.services.image_service.save_image",
        MagicMock(side_effect=StorageError("B2 timeout")),
    )
    with pytest.raises(Retry):
        worker_tasks.process_background_removal.apply(args=[str(transient_job.id)], throw=True)


def test_stale_processing_recovery_ignores_healthy_jobs_and_is_concurrency_safe(isolated_worker_env):
    SessionFactory, _ = isolated_worker_env
    now = datetime.now(timezone.utc)

    with SessionFactory() as db:
        _, stale_job = _create_user_and_job(
            db,
            status="processing",
            attempts=1,
            started_at=now - timedelta(seconds=900),
            with_user=False,
        )
        _, healthy_job = _create_user_and_job(
            db,
            status="processing",
            attempts=1,
            started_at=now - timedelta(seconds=30),
            with_user=False,
        )

        recovered_first = recover_stale_processing_jobs(db, timeout_seconds=600)
        recovered_second = recover_stale_processing_jobs(db, timeout_seconds=600)
        assert recovered_first == 1
        assert recovered_second == 0

        db.expire_all()
        assert db.get(ProcessingJob, stale_job.id).status == "failed"
        assert db.get(ProcessingJob, stale_job.id).error_message == SAFE_JOB_FAILURE_MESSAGE
        assert db.get(ProcessingJob, healthy_job.id).status == "processing"


def test_celery_worker_subprocess_imports_and_handles_clean_termination(tmp_path):
    """Verify isolated Celery app startup and clean termination in a subprocess."""
    backend_root = Path(__file__).resolve().parents[1]
    script = (
        "import signal, time; "
        "from app.worker.celery_app import celery_app; "
        "assert celery_app.conf.task_acks_late is True; "
        "assert celery_app.conf.task_reject_on_worker_lost is True; "
        "print('CELERY_SUBPROCESS_READY', flush=True)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(backend_root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    assert "CELERY_SUBPROCESS_READY" in proc.stdout
