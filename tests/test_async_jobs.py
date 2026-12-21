import io
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from alembic import command
from alembic.config import Config
from celery.exceptions import Retry
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_optional_current_user
from app.api.routes import remove_background as remove_bg_route
from app.core.config import settings
from app.db.database import Base, get_db
from app.main import app as main_app
from app.models.image import Image as ImageModel
from app.models.processing_job import ProcessingJob
from app.models.user import User
from app.services import image_storage_service
from app.services.job_service import (
    SAFE_JOB_FAILURE_MESSAGE,
    cleanup_expired_guest_jobs,
    recover_stale_processing_jobs,
)
from app.worker import tasks as worker_tasks


def _make_png_bytes(width: int = 16, height: int = 16) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(20, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)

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
    yield SessionFactory, storage_root
    main_app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()


def _create_user(db, email: str = "owner@example.com") -> User:
    user = User(
        id=uuid.uuid4(),
        name="Test User",
        email=email,
        password_hash="argon2-placeholder-hash",
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# --------------------------------------------------
# 1. Job Submission Tests
# --------------------------------------------------


def test_guest_submission_returns_202_with_capability(isolated_env, monkeypatch):
    SessionFactory, _ = isolated_env
    enqueued = []
    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        lambda args, task_id: enqueued.append((args, task_id)) or SimpleNamespace(id=task_id),
    )
    main_app.dependency_overrides[get_optional_current_user] = lambda: None

    with TestClient(main_app) as client:
        resp = client.post(
            "/api/v1/remove-background",
            files={"file": ("photo.png", _make_png_bytes(), "image/png")},
        )

    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "queued"
    assert data["job_id"]
    assert data["access_token"]
    assert len(enqueued) == 1

    with SessionFactory() as db:
        job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == uuid.UUID(data["job_id"])))
        assert job is not None
        assert job.status == "queued"
        assert job.user_id is None
        assert job.access_token_hash is not None
        assert data["access_token"] not in job.access_token_hash


def test_authenticated_submission_returns_202_without_guest_token(isolated_env, monkeypatch):
    SessionFactory, _ = isolated_env
    with SessionFactory() as db:
        user = _create_user(db)

    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        lambda args, task_id: SimpleNamespace(id=task_id),
    )
    main_app.dependency_overrides[get_optional_current_user] = lambda: user

    with TestClient(main_app) as client:
        resp = client.post(
            "/api/v1/remove-background",
            files={"file": ("auth.png", _make_png_bytes(), "image/png")},
        )

    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "queued"
    assert "access_token" not in data


def test_invalid_and_oversized_images_rejected_before_enqueue(isolated_env, monkeypatch):
    SessionFactory, _ = isolated_env
    apply_mock = MagicMock()
    monkeypatch.setattr(remove_bg_route.process_background_removal, "apply_async", apply_mock)
    main_app.dependency_overrides[get_optional_current_user] = lambda: None

    buf = io.BytesIO()
    Image.new("RGB", (4097, 1)).save(buf, format="PNG")
    oversized = buf.getvalue()

    with TestClient(main_app) as client:
        r_invalid = client.post(
            "/api/v1/remove-background",
            files={"file": ("bad.png", b"not-an-image", "image/png")},
        )
        r_dim = client.post(
            "/api/v1/remove-background",
            files={"file": ("wide.png", oversized, "image/png")},
        )

    assert r_invalid.status_code == 400
    assert r_dim.status_code == 400
    apply_mock.assert_not_called()
    with SessionFactory() as db:
        assert db.scalars(select(ProcessingJob)).all() == []


def test_redis_enqueue_failure_returns_503_and_cleans_up_job(isolated_env, monkeypatch):
    SessionFactory, storage_root = isolated_env

    def _fail_enqueue(*_args, **_kwargs):
        raise ConnectionError("Redis unavailable")

    monkeypatch.setattr(remove_bg_route.process_background_removal, "apply_async", _fail_enqueue)
    main_app.dependency_overrides[get_optional_current_user] = lambda: None

    with TestClient(main_app) as client:
        resp = client.post(
            "/api/v1/remove-background",
            files={"file": ("photo.png", _make_png_bytes(), "image/png")},
        )

    assert resp.status_code == 503
    assert "Redis" not in resp.json()["detail"]
    with SessionFactory() as db:
        assert db.scalars(select(ProcessingJob)).all() == []
    assert list(storage_root.rglob("*original*")) == []


# --------------------------------------------------
# 2. Worker & Model Lifecycle Tests
# --------------------------------------------------


class _CountingFakeModel:
    def __init__(self):
        self.load_calls = 0
        self.infer_calls = 0

    def load_model(self):
        self.load_calls += 1

    def remove_background(self, image: Image.Image) -> Image.Image:
        self.infer_calls += 1
        return Image.new("RGBA", image.size, color=(0, 255, 0, 128))


def test_worker_processes_authenticated_and_guest_jobs_and_reuses_model(isolated_env, monkeypatch):
    SessionFactory, _ = isolated_env
    fake_model = _CountingFakeModel()
    monkeypatch.setattr(worker_tasks, "_loaded_models", set())
    monkeypatch.setattr(worker_tasks.model_manager, "get_model", lambda _name: fake_model)
    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        lambda args, task_id: SimpleNamespace(id=task_id),
    )

    with SessionFactory() as db:
        user = _create_user(db)

    with TestClient(main_app) as client:
        main_app.dependency_overrides[get_optional_current_user] = lambda: user
        auth_sub = client.post(
            "/api/v1/remove-background",
            files={"file": ("auth.png", _make_png_bytes(), "image/png")},
        ).json()

        main_app.dependency_overrides[get_optional_current_user] = lambda: None
        guest_sub = client.post(
            "/api/v1/remove-background",
            files={"file": ("guest.png", _make_png_bytes(), "image/png")},
        ).json()

    res_auth = worker_tasks.process_background_removal.run(auth_sub["job_id"])
    res_guest = worker_tasks.process_background_removal.run(guest_sub["job_id"])
    # Duplicate delivery on completed job must be idempotent and not create duplicate Image rows
    res_dup = worker_tasks.process_background_removal.run(auth_sub["job_id"])

    assert res_auth["status"] == "completed"
    assert res_guest["status"] == "completed"
    assert res_dup["status"] == "completed"
    assert fake_model.load_calls == 1
    assert fake_model.infer_calls == 2

    with SessionFactory() as db:
        images = db.scalars(select(ImageModel).where(ImageModel.user_id == user.id)).all()
        assert len(images) == 1
        auth_job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == uuid.UUID(auth_sub["job_id"])))
        assert auth_job.image_id == images[0].id


def test_worker_marks_permanent_failure_without_retry(isolated_env, monkeypatch):
    SessionFactory, _ = isolated_env
    job_id = uuid.uuid4()
    with SessionFactory() as db:
        db.add(
            ProcessingJob(
                id=job_id,
                user_id=None,
                access_token_hash="a" * 64,
                original_filename="missing.png",
                content_type="image/png",
                size_bytes=10,
                input_storage_key=f"guests/{job_id}/original.png",
                model_name="birefnet",
                status="queued",
            )
        )
        db.commit()

    retry_mock = MagicMock(side_effect=AssertionError("Should not retry permanent error"))
    monkeypatch.setattr(worker_tasks.process_background_removal, "retry", retry_mock)

    result = worker_tasks.process_background_removal.run(str(job_id))
    assert result["status"] == "failed"
    retry_mock.assert_not_called()

    with SessionFactory() as db:
        job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        assert job.status == "failed"
        assert job.error_message == SAFE_JOB_FAILURE_MESSAGE


def test_worker_retries_transient_failure(isolated_env, monkeypatch):
    SessionFactory, _ = isolated_env
    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        lambda args, task_id: SimpleNamespace(id=task_id),
    )
    main_app.dependency_overrides[get_optional_current_user] = lambda: None

    with TestClient(main_app) as client:
        sub = client.post(
            "/api/v1/remove-background",
            files={"file": ("retry.png", _make_png_bytes(), "image/png")},
        ).json()

    class _TransientFailModel:
        def load_model(self):
            pass

        def remove_background(self, _img):
            raise OSError("Temporary I/O glitch")

    monkeypatch.setattr(worker_tasks, "_loaded_models", {"birefnet"})
    monkeypatch.setattr(worker_tasks.model_manager, "get_model", lambda _name: _TransientFailModel())
    retry_mock = MagicMock(side_effect=Retry("retrying"))
    monkeypatch.setattr(worker_tasks.process_background_removal, "retry", retry_mock)

    with pytest.raises(Retry):
        worker_tasks.process_background_removal.run(sub["job_id"])

    retry_mock.assert_called_once()


def test_api_lifespan_does_not_load_ai_models(monkeypatch):
    get_model_mock = MagicMock(side_effect=AssertionError("API must not load AI models"))
    monkeypatch.setattr("app.services.model_registry.model_manager.get_model", get_model_mock)

    with TestClient(main_app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    get_model_mock.assert_not_called()


# --------------------------------------------------
# 3. Job Status & Result Retrieval Security Tests
# --------------------------------------------------


def test_job_status_and_result_ownership_and_capability(isolated_env, monkeypatch):
    SessionFactory, _ = isolated_env
    fake_model = _CountingFakeModel()
    monkeypatch.setattr(worker_tasks, "_loaded_models", set())
    monkeypatch.setattr(worker_tasks.model_manager, "get_model", lambda _name: fake_model)
    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        lambda args, task_id: SimpleNamespace(id=task_id),
    )

    with SessionFactory() as db:
        owner = _create_user(db, email="owner1@example.com")
        other = _create_user(db, email="other@example.com")

    with TestClient(main_app) as client:
        main_app.dependency_overrides[get_optional_current_user] = lambda: owner
        auth_sub = client.post(
            "/api/v1/remove-background",
            files={"file": ("owner.png", _make_png_bytes(), "image/png")},
        ).json()

        # Pending/queued job result must not be exposed
        assert client.get(f"/api/v1/jobs/{auth_sub['job_id']}/result").status_code == 409

        # Other user cannot view owner's job
        main_app.dependency_overrides[get_optional_current_user] = lambda: other
        assert client.get(f"/api/v1/jobs/{auth_sub['job_id']}").status_code == 404
        assert client.get(f"/api/v1/jobs/{auth_sub['job_id']}/result").status_code == 404

        # Unknown job ID returns 404
        assert client.get(f"/api/v1/jobs/{uuid.uuid4()}").status_code == 404

        # Complete owner job
        worker_tasks.process_background_removal.run(auth_sub["job_id"])
        main_app.dependency_overrides[get_optional_current_user] = lambda: owner
        status_resp = client.get(f"/api/v1/jobs/{auth_sub['job_id']}")
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["status"] == "completed"
        assert status_data["image_id"]
        assert status_data["result_url"] == f"/api/v1/jobs/{auth_sub['job_id']}/result"

        result_resp = client.get(status_data["result_url"])
        assert result_resp.status_code == 200
        assert result_resp.headers["content-type"] == "image/png"
        assert result_resp.headers["X-Image-ID"] == status_data["image_id"]

        # Guest capability checks
        main_app.dependency_overrides[get_optional_current_user] = lambda: None
        guest_sub = client.post(
            "/api/v1/remove-background",
            files={"file": ("guest.png", _make_png_bytes(), "image/png")},
        ).json()

        assert client.get(f"/api/v1/jobs/{guest_sub['job_id']}").status_code == 404
        assert client.get(
            f"/api/v1/jobs/{guest_sub['job_id']}",
            headers={"X-Job-Token": "wrong-token"},
        ).status_code == 404

        worker_tasks.process_background_removal.run(guest_sub["job_id"])
        assert client.get(
            f"/api/v1/jobs/{guest_sub['job_id']}",
            headers={"X-Job-Token": guest_sub["access_token"]},
        ).status_code == 200
        guest_result = client.get(
            f"/api/v1/jobs/{guest_sub['job_id']}/result",
            headers={"X-Job-Token": guest_sub["access_token"]},
        )
        assert guest_result.status_code == 200
        assert guest_result.headers["content-type"] == "image/png"


def test_expired_guest_job_cannot_be_retrieved_and_cleans_up(isolated_env, monkeypatch):
    SessionFactory, _ = isolated_env
    fake_model = _CountingFakeModel()
    monkeypatch.setattr(worker_tasks, "_loaded_models", set())
    monkeypatch.setattr(worker_tasks.model_manager, "get_model", lambda _name: fake_model)
    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        lambda args, task_id: SimpleNamespace(id=task_id),
    )
    main_app.dependency_overrides[get_optional_current_user] = lambda: None

    with TestClient(main_app) as client:
        guest_sub = client.post(
            "/api/v1/remove-background",
            files={"file": ("guest.png", _make_png_bytes(), "image/png")},
        ).json()
        worker_tasks.process_background_removal.run(guest_sub["job_id"])

        with SessionFactory() as db:
            job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == uuid.UUID(guest_sub["job_id"])))
            job.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            db.commit()

        assert client.get(
            f"/api/v1/jobs/{guest_sub['job_id']}",
            headers={"X-Job-Token": guest_sub["access_token"]},
        ).status_code == 404
        assert client.get(
            f"/api/v1/jobs/{guest_sub['job_id']}/result",
            headers={"X-Job-Token": guest_sub["access_token"]},
        ).status_code == 410

    with SessionFactory() as db:
        cleaned = cleanup_expired_guest_jobs(db)
        assert cleaned == 1


def test_stale_processing_job_recovery(isolated_env):
    SessionFactory, _ = isolated_env
    job_id = uuid.uuid4()
    with SessionFactory() as db:
        db.add(
            ProcessingJob(
                id=job_id,
                user_id=None,
                access_token_hash="b" * 64,
                original_filename="stale.png",
                content_type="image/png",
                size_bytes=10,
                input_storage_key=f"guests/{job_id}/original.png",
                model_name="birefnet",
                status="processing",
                started_at=datetime.now(timezone.utc) - timedelta(seconds=900),
            )
        )
        db.commit()

        recovered = recover_stale_processing_jobs(db, timeout_seconds=600)
        assert recovered == 1
        job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        assert job.status == "failed"
        assert job.error_message == SAFE_JOB_FAILURE_MESSAGE


def test_alembic_migration_upgrade_and_downgrade_on_sqlite(tmp_path, monkeypatch):
    db_file = tmp_path / "migration_test.db"
    alembic_ini = Path(__file__).resolve().parents[1] / "alembic.ini"
    cfg = Config(str(alembic_ini))

    from sqlalchemy.engine import URL

    sqlite_url = URL.create(drivername="sqlite", database=str(db_file))
    monkeypatch.setattr(
        type(settings),
        "DATABASE_URL",
        property(lambda _self: sqlite_url),
    )
    monkeypatch.setattr(
        type(settings),
        "MIGRATION_DATABASE_URL",
        property(lambda _self: str(sqlite_url)),
    )

    # Create prerequisite tables and stamp at the previous head (a21c90f4e12b)
    # because older migration 37c45a79ead9 uses PostgreSQL ALTER COLUMN syntax.
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(
        engine,
        tables=[
            Base.metadata.tables["users"],
            Base.metadata.tables["images"],
            Base.metadata.tables["refresh_sessions"],
        ],
    )
    engine.dispose()
    command.stamp(cfg, "a21c90f4e12b")

    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db_file}")
    tables = inspect(engine).get_table_names()
    assert "processing_jobs" in tables
    engine.dispose()

    command.downgrade(cfg, "a21c90f4e12b")
    engine = create_engine(f"sqlite:///{db_file}")
    tables_after = inspect(engine).get_table_names()
    assert "processing_jobs" not in tables_after
    engine.dispose()
