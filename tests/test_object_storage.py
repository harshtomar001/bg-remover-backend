import io
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from fastapi.testclient import TestClient
from PIL import Image as PILImage
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_current_user, get_optional_current_user
from app.core.config import Settings, settings
from app.db.database import Base, get_db
from app.main import app
from app.models.image import Image as ImageModel
from app.models.processing_job import ProcessingJob
from app.models.user import User
from app.services import image_service, image_storage_service, job_service
from app.services.local_storage import LocalFilesystemStorage
from app.services.s3_storage import S3ObjectStorage
from app.services.storage_interface import StorageError, StorageInterface
from app.worker import tasks


class _ClosingTrackingBody:
    """Mimics botocore StreamingBody and tracks close() calls."""

    def __init__(self, payload: bytes, chunk_size: int = 4) -> None:
        self._payload = payload
        self._chunk_size = chunk_size
        self.closed = False

    def iter_chunks(self, chunk_size: int = 65536):
        step = min(chunk_size, self._chunk_size) if self._chunk_size > 0 else chunk_size
        for i in range(0, len(self._payload), step):
            yield self._payload[i : i + step]

    def read(self, amt: int | None = None) -> bytes:
        if amt is None:
            return self._payload
        return self._payload[:amt]

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_storage():
    image_storage_service.reset_storage_cache()
    yield
    image_storage_service.reset_storage_cache()


# ---------------------------------------------------------------------------
# Interface & Factory Tests (1 - 4)
# ---------------------------------------------------------------------------


def test_adapters_implement_storage_interface(tmp_path):
    local = LocalFilesystemStorage(tmp_path)
    s3 = S3ObjectStorage(bucket="test-bucket", region="us-east-1", client=MagicMock())
    assert isinstance(local, StorageInterface)
    assert isinstance(s3, StorageInterface)


def test_storage_factory_selects_local(monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    storage = image_storage_service.get_storage()
    assert isinstance(storage, LocalFilesystemStorage)


def test_storage_factory_selects_s3_and_reuses_client(monkeypatch):
    fake_client = MagicMock()
    created_clients = []

    def fake_boto3_client(**kwargs):
        created_clients.append(kwargs)
        return fake_client

    monkeypatch.setattr("app.services.s3_storage.boto3.client", fake_boto3_client)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET", "bgremove-prod")
    monkeypatch.setattr(settings, "S3_REGION", "auto")
    monkeypatch.setattr(settings, "S3_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com")
    monkeypatch.setattr(settings, "S3_ACCESS_KEY_ID", "test-ak")
    monkeypatch.setattr(settings, "S3_SECRET_ACCESS_KEY", "test-sk")
    monkeypatch.setattr(settings, "S3_PREFIX", "env/prod")
    monkeypatch.setattr(settings, "S3_ADDRESSING_STYLE", "path")

    first = image_storage_service.get_storage()
    second = image_storage_service.get_storage()

    assert isinstance(first, S3ObjectStorage)
    assert first is second
    assert len(created_clients) == 1
    assert created_clients[0]["endpoint_url"] == "https://example.r2.cloudflarestorage.com"
    assert created_clients[0]["region_name"] == "auto"


def test_invalid_storage_backend_rejected(monkeypatch):
    with pytest.raises(ValueError):
        Settings(
            DB_PASSWORD="pw",
            JWT_SECRET_KEY="secret",
            STORAGE_BACKEND="gcs",  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="S3_BUCKET"):
        Settings(
            DB_PASSWORD="pw",
            JWT_SECRET_KEY="secret",
            STORAGE_BACKEND="s3",
            S3_BUCKET=None,
        )

    with pytest.raises(ValueError, match="S3_ACCESS_KEY_ID"):
        Settings(
            DB_PASSWORD="pw",
            JWT_SECRET_KEY="secret",
            STORAGE_BACKEND="s3",
            S3_BUCKET="bucket",
            S3_ACCESS_KEY_ID="only-key",
            S3_SECRET_ACCESS_KEY=None,
        )

    monkeypatch.setattr(settings, "STORAGE_BACKEND", "invalid-backend")
    with pytest.raises(ValueError, match="Unsupported STORAGE_BACKEND"):
        image_storage_service.get_storage()


# ---------------------------------------------------------------------------
# Local Adapter Regression Tests (5 - 10)
# ---------------------------------------------------------------------------


def test_local_save_retrieve_stream_and_delete(tmp_path):
    local = LocalFilesystemStorage(tmp_path)

    orig_key = "users/u1/originals/img.jpg"
    proc_key = "users/u1/processed/img.png"

    local.save_bytes(orig_key, b"orig-jpeg", content_type="image/jpeg")
    local.save_fileobj(proc_key, io.BytesIO(b"proc-png"), content_type="image/png")

    assert local.exists(orig_key) is True
    assert local.exists(proc_key) is True
    assert local.read_bytes(orig_key) == b"orig-jpeg"

    stream = local.open_stream(proc_key)
    assert b"".join(stream.iter_chunks(chunk_size=3)) == b"proc-png"

    assert local.delete_object(orig_key) is True
    assert local.delete_object(orig_key) is False
    assert local.exists(orig_key) is False


def test_local_rejects_path_traversal_and_preserves_atomic_writes(tmp_path, monkeypatch):
    local = LocalFilesystemStorage(tmp_path)

    for bad_key in ["", "../escape.png", "/etc/passwd", "a\\b.png", "C:evil.png", "a//b.png"]:
        with pytest.raises(ValueError):
            local.resolve_path(bad_key)

    key = "users/u1/originals/atomic.png"
    local.save_bytes(key, b"initial-data")

    def boom(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr("app.services.local_storage.os.replace", boom)
    with pytest.raises(OSError):
        local.save_bytes(key, b"new-data")

    assert local.read_bytes(key) == b"initial-data"


# ---------------------------------------------------------------------------
# S3 Adapter Tests with Botocore Stubber & Mocks (11 - 20)
# ---------------------------------------------------------------------------


def test_s3_upload_original_and_processed_preserves_content_type_and_prefix():
    s3_client = boto3.client("s3", region_name="us-east-1")
    stubber = Stubber(s3_client)

    stubber.add_response(
        "put_object",
        {"ETag": '"abc123"'},
        expected_params={
            "Bucket": "my-bucket",
            "Key": "prod/users/u1/originals/1.jpg",
            "Body": b"jpeg-bytes",
            "ContentType": "image/jpeg",
        },
    )
    stubber.add_response(
        "put_object",
        {"ETag": '"def456"'},
        expected_params={
            "Bucket": "my-bucket",
            "Key": "prod/users/u1/processed/1.png",
            "Body": b"png-bytes",
            "ContentType": "image/png",
        },
    )

    storage = S3ObjectStorage(
        bucket="my-bucket",
        region="us-east-1",
        prefix="/prod/",
        client=s3_client,
    )

    with stubber:
        assert storage.save_bytes("users/u1/originals/1.jpg", b"jpeg-bytes", content_type="image/jpeg") == "users/u1/originals/1.jpg"
        assert storage.save_bytes("users/u1/processed/1.png", b"png-bytes", content_type="image/png") == "users/u1/processed/1.png"

    stubber.assert_no_pending_responses()


def test_s3_retrieve_stream_and_close_body():
    s3_client = boto3.client("s3", region_name="us-east-1")
    stubber = Stubber(s3_client)

    read_body = _ClosingTrackingBody(b"hello-bytes")
    stream_body = _ClosingTrackingBody(b"streamed-png-data", chunk_size=5)

    stubber.add_response(
        "get_object",
        {"Body": read_body, "ContentType": "image/png", "ContentLength": 11},
        expected_params={"Bucket": "my-bucket", "Key": "users/u1/processed/1.png"},
    )
    stubber.add_response(
        "get_object",
        {"Body": stream_body, "ContentType": "image/png", "ContentLength": 17},
        expected_params={"Bucket": "my-bucket", "Key": "users/u1/processed/1.png"},
    )

    storage = S3ObjectStorage(bucket="my-bucket", region="us-east-1", client=s3_client)

    with stubber:
        assert storage.read_bytes("users/u1/processed/1.png") == b"hello-bytes"
        assert read_body.closed is True

        obj_stream = storage.open_stream("users/u1/processed/1.png")
        chunks = list(obj_stream.iter_chunks(chunk_size=5))
        assert b"".join(chunks) == b"streamed-png-data"
        assert stream_body.closed is True

    stubber.assert_no_pending_responses()


def test_s3_delete_missing_and_exists():
    s3_client = boto3.client("s3", region_name="us-east-1")
    stubber = Stubber(s3_client)

    stubber.add_response(
        "delete_object",
        {},
        expected_params={"Bucket": "my-bucket", "Key": "guests/g1/processed.png"},
    )
    stubber.add_client_error(
        "head_object",
        service_error_code="404",
        service_message="Not Found",
        http_status_code=404,
        expected_params={"Bucket": "my-bucket", "Key": "guests/g1/processed.png"},
    )
    stubber.add_client_error(
        "get_object",
        service_error_code="NoSuchKey",
        service_message="The specified key does not exist.",
        http_status_code=404,
        expected_params={"Bucket": "my-bucket", "Key": "guests/g1/processed.png"},
    )

    storage = S3ObjectStorage(bucket="my-bucket", region="us-east-1", client=s3_client)

    with stubber:
        assert storage.delete_object("guests/g1/processed.png") is True
        assert storage.exists("guests/g1/processed.png") is False
        with pytest.raises(FileNotFoundError):
            storage.read_bytes("guests/g1/processed.png")

    stubber.assert_no_pending_responses()


def test_s3_key_validation_and_service_failure_handling():
    fake_client = MagicMock()
    storage = S3ObjectStorage(
        bucket="secret-prod-bucket",
        region="us-east-1",
        prefix="tenant-a",
        client=fake_client,
    )

    for bad_key in ["../other-bucket/key.png", "/abs/path.png", "a\\b.png", ""]:
        with pytest.raises(ValueError):
            storage.resolve_object_key(bad_key)

    assert storage.resolve_object_key("users/u1/1.png") == "tenant-a/users/u1/1.png"

    fake_client.get_object.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "Access Denied for secret-prod-bucket"}},
        "GetObject",
    )
    with pytest.raises(StorageError) as exc_info:
        storage.read_bytes("users/u1/1.png")
    # Safe error must not leak bucket name
    assert "secret-prod-bucket" not in str(exc_info.value)


def test_s3_delete_prefix_batches():
    fake_client = MagicMock()
    paginator = MagicMock()
    paginator.paginate.return_value = [
        {"Contents": [{"Key": "app/users/u1/a.png"}, {"Key": "app/users/u1/b.png"}]}
    ]
    fake_client.get_paginator.return_value = paginator
    fake_client.delete_objects.return_value = {"Errors": []}

    storage = S3ObjectStorage(
        bucket="my-bucket",
        region="us-east-1",
        prefix="app",
        client=fake_client,
    )
    assert storage.delete_prefix("users/u1") is True
    fake_client.delete_objects.assert_called_once_with(
        Bucket="my-bucket",
        Delete={
            "Objects": [
                {"Key": "app/users/u1/a.png"},
                {"Key": "app/users/u1/b.png"},
            ],
            "Quiet": True,
        },
    )


def test_s3_delete_prefix_surfaces_per_object_failures():
    fake_client = MagicMock()
    paginator = MagicMock()
    paginator.paginate.return_value = [
        {"Contents": [{"Key": "users/u1/a.png"}]}
    ]
    fake_client.get_paginator.return_value = paginator
    fake_client.delete_objects.return_value = {
        "Errors": [{"Key": "users/u1/a.png", "Code": "AccessDenied"}]
    }

    storage = S3ObjectStorage(
        bucket="my-bucket",
        region="us-east-1",
        client=fake_client,
    )

    with pytest.raises(StorageError, match="Failed to delete objects under prefix"):
        storage.delete_prefix("users/u1")


# ---------------------------------------------------------------------------
# Application Integration Tests (21 - 30)
# ---------------------------------------------------------------------------


def _make_png_bytes(size=(16, 16), color=(10, 20, 30, 255)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def isolated_app(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(tasks, "SessionLocal", SessionFactory)

    def override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    yield SessionFactory, storage_root
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def test_end_to_end_authenticated_and_guest_storage_and_cleanup(isolated_app, monkeypatch):
    SessionFactory, storage_root = isolated_app

    class _FakeModel:
        def remove_background(self, img):
            return PILImage.new("RGBA", img.size, (0, 255, 0, 128))

    monkeypatch.setattr(tasks, "get_or_load_model", lambda _name: _FakeModel())

    enqueued: list[str] = []

    def fake_apply_async(*, args, task_id, **_kwargs):
        job_id = args[0]
        enqueued.append(job_id)
        return MagicMock(id=task_id)

    monkeypatch.setattr(
        "app.api.routes.remove_background.process_background_removal.apply_async",
        fake_apply_async,
    )

    # Create two users to verify ownership isolation
    with SessionFactory() as db:
        owner = User(
            id=uuid.uuid4(),
            email="owner@example.com",
            password_hash="hash",
            name="Owner",
            is_active=True,
        )
        other_user = User(
            id=uuid.uuid4(),
            email="other@example.com",
            password_hash="hash",
            name="Other",
            is_active=True,
        )
        db.add_all([owner, other_user])
        db.commit()
        owner_id = owner.id
        other_id = other_user.id

    png_bytes = _make_png_bytes()

    # 1. Guest submission, worker execution, streaming result, and cleanup
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/remove-background",
            files={"file": ("guest.png", png_bytes, "image/png")},
        )
        assert resp.status_code == 202
        guest_data = resp.json()
        guest_job_id = guest_data["job_id"]
        guest_token = guest_data["access_token"]

        worker_result = tasks.process_background_removal.run(guest_job_id)
        assert worker_result["status"] == "completed"

        result_resp = client.get(
            f"/api/v1/jobs/{guest_job_id}/result",
            headers={"X-Job-Token": guest_token},
        )
        assert result_resp.status_code == 200
        assert result_resp.headers["content-type"] == "image/png"
        assert result_resp.headers["cache-control"] == "private, no-store"
        assert len(result_resp.content) > 0

    # Expire guest job and verify cleanup removes files & record
    with SessionFactory() as db:
        guest_job = db.get(ProcessingJob, uuid.UUID(guest_job_id))
        assert guest_job is not None
        guest_job.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
        deleted_count = job_service.cleanup_expired_guest_jobs(db)
        assert deleted_count == 1
        assert list((storage_root / "guests" / guest_job_id).glob("*")) == []

    # 2. Authenticated submission, worker, history, retrieval, ownership, deletion
    with SessionFactory() as db:
        owner_obj = db.get(User, owner_id)
        app.dependency_overrides[get_current_user] = lambda: owner_obj
        app.dependency_overrides[get_optional_current_user] = lambda: owner_obj

    with TestClient(app) as client:
        auth_resp = client.post(
            "/api/v1/remove-background",
            files={"file": ("auth.png", png_bytes, "image/png")},
        )
        assert auth_resp.status_code == 202
        auth_job_id = auth_resp.json()["job_id"]
        assert enqueued == [guest_job_id, auth_job_id]

        worker_result = tasks.process_background_removal.run(auth_job_id)
        assert worker_result["status"] == "completed"

        status_resp = client.get(f"/api/v1/jobs/{auth_job_id}")
        assert status_resp.status_code == 200
        image_id = status_resp.json()["image_id"]
        assert image_id is not None

        job_dl = client.get(f"/api/v1/jobs/{auth_job_id}/result")
        assert job_dl.status_code == 200
        assert job_dl.headers["x-image-id"] == image_id
        assert job_dl.headers["cache-control"] == "private, max-age=31536000, immutable"

        history_resp = client.get("/images/history")
        assert history_resp.status_code == 200
        assert history_resp.json()["total"] == 1

        orig_resp = client.get(f"/images/{image_id}/original")
        assert orig_resp.status_code == 200
        assert orig_resp.headers["cache-control"] == "private, max-age=31536000, immutable"

        proc_resp = client.get(f"/images/{image_id}/processed")
        assert proc_resp.status_code == 200
        assert proc_resp.headers["cache-control"] == "private, max-age=31536000, immutable"

        # Ownership check: other user cannot access or delete
        with SessionFactory() as db:
            other_obj = db.get(User, other_id)
            app.dependency_overrides[get_current_user] = lambda: other_obj
            app.dependency_overrides[get_optional_current_user] = lambda: other_obj

        assert client.get(f"/images/{image_id}/processed").status_code == 404
        assert client.delete(f"/images/{image_id}").status_code == 404

        # Switch back to owner and delete
        with SessionFactory() as db:
            owner_obj = db.get(User, owner_id)
            app.dependency_overrides[get_current_user] = lambda: owner_obj
            app.dependency_overrides[get_optional_current_user] = lambda: owner_obj

        del_resp = client.delete(f"/images/{image_id}")
        assert del_resp.status_code == 200
        assert client.get(f"/images/{image_id}/processed").status_code == 404


def test_delete_user_image_preserves_db_record_when_storage_fails(monkeypatch):
    db = MagicMock()
    user_id = uuid.uuid4()
    image_id = uuid.uuid4()

    image = ImageModel(
        id=image_id,
        user_id=user_id,
        original_filename="a.png",
        original_storage_key=f"users/{user_id}/originals/{image_id}.png",
        processed_storage_key=f"users/{user_id}/processed/{image_id}.png",
        content_type="image/png",
        size_bytes=123,
        status="completed",
    )

    monkeypatch.setattr(image_service, "get_user_image", lambda *_a, **_kw: image)
    monkeypatch.setattr(
        image_service,
        "delete_image",
        MagicMock(side_effect=StorageError("Storage unavailable")),
    )

    with pytest.raises(StorageError):
        image_service.delete_user_image(db, user_id, image_id)

    db.delete.assert_not_called()
    db.commit.assert_not_called()
