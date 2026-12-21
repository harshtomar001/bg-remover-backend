import io
import uuid
from unittest.mock import MagicMock

import pytest
from celery.contrib.testing.worker import start_worker
from celery.exceptions import Retry
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_optional_current_user
from app.core.config import settings
from app.db.database import Base, get_db
from app.main import app as main_app
from app.models.processing_job import ProcessingJob
from app.services import image_storage_service
from app.services.image_storage_service import StorageError
from app.services.job_service import SAFE_JOB_FAILURE_MESSAGE, hash_job_token
from app.worker import tasks as worker_tasks
from app.worker.celery_app import celery_app


def _make_png_bytes(width: int = 16, height: int = 16) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(30, 110, 210)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def async_worker_env(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "WORKER_PRELOAD_MODEL", False)
    monkeypatch.setattr(settings, "WORKER_METRICS_ENABLED", False)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(worker_tasks, "SessionLocal", SessionFactory)

    def _override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    main_app.dependency_overrides[get_db] = _override_get_db
    main_app.dependency_overrides[get_optional_current_user] = lambda: None
    yield SessionFactory, storage_root
    main_app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()


def _create_queued_guest_job(db, storage_root, *, status: str = "queued", write_input: bool = True) -> ProcessingJob:
    job_id = uuid.uuid4()
    input_key = f"guests/{job_id}/original.png"
    if write_input:
        image_storage_service.save_image(input_key, _make_png_bytes(), content_type="image/png")

    job = ProcessingJob(
        id=job_id,
        user_id=None,
        access_token_hash=hash_job_token("guest-token"),
        original_filename="sample.png",
        content_type="image/png",
        size_bytes=128,
        input_storage_key=input_key,
        model_name="inspyrenet",
        status=status,
        celery_task_id=str(job_id),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


# --------------------------------------------------
# Scope B: Embedded Celery Worker (memory:// broker)
# --------------------------------------------------


def test_embedded_celery_worker_consumes_and_completes_api_job(async_worker_env, monkeypatch):
    SessionFactory, storage_root = async_worker_env
    infer_calls = 0

    class FakeModel:
        def remove_background(self, img):
            nonlocal infer_calls
            infer_calls += 1
            return img.convert("RGBA")

    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _name: FakeModel())

    # Route Celery app to in-memory broker/backend for isolated async execution
    celery_app.conf.broker_url = "memory://"
    celery_app.conf.result_backend = "cache+memory://"

    with start_worker(
        celery_app,
        pool="solo",
        queues=[settings.CELERY_TASK_DEFAULT_QUEUE],
        perform_ping_check=False,
    ):
        with TestClient(main_app) as client:
            submit_resp = client.post(
                "/api/v1/remove-background",
                files={"file": ("input.png", _make_png_bytes(), "image/png")},
            )
            assert submit_resp.status_code == 202
            data = submit_resp.json()
            job_id = data["job_id"]
            guest_token = data["access_token"]

            async_result = celery_app.AsyncResult(job_id)
            worker_out = async_result.get(timeout=15)
            assert worker_out["status"] == "completed"

            status_resp = client.get(
                f"/api/v1/jobs/{job_id}",
                headers={"X-Job-Token": guest_token},
            )
            assert status_resp.status_code == 200
            assert status_resp.json()["status"] == "completed"

            result_resp = client.get(
                f"/api/v1/jobs/{job_id}/result",
                headers={"X-Job-Token": guest_token},
            )
            assert result_resp.status_code == 200
            with Image.open(io.BytesIO(result_resp.content)) as out_img:
                assert out_img.format == "PNG"
                assert out_img.mode == "RGBA"

            # Duplicate async dispatch must no-op without re-running inference
            dup_res = worker_tasks.process_background_removal.apply_async(args=[job_id]).get(timeout=10)
            assert dup_res["status"] == "completed"
            assert infer_calls == 1
            assert (storage_root / f"guests/{job_id}/processed.png").is_file()


# --------------------------------------------------
# Scope C: Worker Failure, Retry & Cleanup Paths
# --------------------------------------------------


def test_worker_inference_transient_failure_retries_and_exhausts_to_failed(async_worker_env, monkeypatch):
    SessionFactory, storage_root = async_worker_env

    class FailingModel:
        def remove_background(self, _img):
            raise RuntimeError("transient inference crash")

    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _name: FailingModel())

    with SessionFactory() as db:
        job = _create_queued_guest_job(db, storage_root)
        job_id = job.id

    # Attempt 1: transient failure triggers retry (countdown) and re-queues
    monkeypatch.setattr(worker_tasks.process_background_removal, "retry", MagicMock(side_effect=Retry("retry")))
    with pytest.raises(Retry):
        worker_tasks.process_background_removal.run(str(job_id))

    with SessionFactory() as db:
        row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        assert row is not None and row.status == "queued" and row.attempts == 1
        assert row.processed_storage_key is None

    # Exhaust retries -> terminal failed
    monkeypatch.setattr(worker_tasks.process_background_removal.request, "retries", 2, raising=False)
    res = worker_tasks.process_background_removal.run(str(job_id))
    assert res["status"] == "failed"

    with SessionFactory() as db:
        row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        assert row is not None
        assert row.status == "failed"
        assert row.error_message == SAFE_JOB_FAILURE_MESSAGE
        assert not (storage_root / f"guests/{job_id}/processed.png").exists()


def test_worker_storage_write_failure_marks_failed_after_retry_exhaustion(async_worker_env, monkeypatch):
    SessionFactory, storage_root = async_worker_env

    class OkModel:
        def remove_background(self, img):
            return img.convert("RGBA")

    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _name: OkModel())
    monkeypatch.setattr(worker_tasks, "save_image", MagicMock(side_effect=StorageError("disk full")))
    monkeypatch.setattr(worker_tasks.process_background_removal.request, "retries", 2, raising=False)

    with SessionFactory() as db:
        job = _create_queued_guest_job(db, storage_root)
        job_id = job.id

    res = worker_tasks.process_background_removal.run(str(job_id))
    assert res["status"] == "failed"

    with SessionFactory() as db:
        row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        assert row is not None and row.status == "failed"
        assert row.processed_storage_key is None


def test_worker_missing_staged_input_fails_permanently_without_retry(async_worker_env):
    SessionFactory, storage_root = async_worker_env
    with SessionFactory() as db:
        job = _create_queued_guest_job(db, storage_root, write_input=False)
        job_id = job.id

    res = worker_tasks.process_background_removal.run(str(job_id))
    assert res["status"] == "failed"

    with SessionFactory() as db:
        row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        assert row is not None and row.status == "failed" and row.attempts == 1


def test_worker_skips_deleted_and_already_failed_jobs(async_worker_env, monkeypatch):
    SessionFactory, storage_root = async_worker_env
    infer_mock = MagicMock()
    monkeypatch.setattr(worker_tasks, "get_or_load_model", lambda _name: MagicMock(remove_background=infer_mock))

    # Deleted / nonexistent job
    assert worker_tasks.process_background_removal.run(str(uuid.uuid4()))["status"] == "not_found"

    # Already failed job
    with SessionFactory() as db:
        failed_job = _create_queued_guest_job(db, storage_root, status="failed")
    assert worker_tasks.process_background_removal.run(str(failed_job.id))["status"] == "skipped"
    infer_mock.assert_not_called()
