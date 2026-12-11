import io
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api.dependencies import get_optional_current_user
from app.api.routes import remove_background as route_module
from app.db.database import get_db


def create_image_bytes(image_format="PNG"):
    buffer = io.BytesIO()
    image = Image.new("RGB", (32, 32), color=(120, 150, 200))
    image.save(buffer, format=image_format)
    return buffer.getvalue()


@pytest.fixture
def test_app():
    app = FastAPI()
    app.include_router(route_module.router, prefix="/api/v1")
    app.dependency_overrides[get_optional_current_user] = lambda: None
    app.dependency_overrides[get_db] = lambda: object()
    yield app
    app.dependency_overrides.clear()


@pytest.fixture
def client(test_app):
    with TestClient(test_app) as test_client:
        yield test_client


@pytest.fixture
def fake_model(monkeypatch):
    enqueued = []

    def _stage(_db, **kwargs):
        job_id = uuid.uuid4()
        job = SimpleNamespace(
            id=job_id,
            status="pending",
            input_storage_key=f"staged/{job_id}.png",
        )
        token = None if kwargs.get("user_id") is not None else "guest-capability-token"
        return job, token

    monkeypatch.setattr(route_module, "stage_and_create_job", _stage)
    monkeypatch.setattr(
        route_module.process_background_removal,
        "apply_async",
        lambda args, task_id: enqueued.append((args, task_id)) or SimpleNamespace(id=task_id),
    )
    monkeypatch.setattr(
        route_module,
        "mark_job_queued",
        lambda _db, job, _task_id: setattr(job, "status", "queued") or job,
    )
    monkeypatch.setattr(route_module, "cleanup_failed_submission", Mock())
    return enqueued


@pytest.fixture
def fake_user():
    return SimpleNamespace(id=uuid.uuid4(), is_active=True)


# --------------------------------------------------
# 1. Guest Processing Tests
# --------------------------------------------------


@pytest.mark.parametrize(
    "image_format,filename,content_type",
    [
        ("PNG", "input.png", "image/png"),
        ("JPEG", "input.jpg", "image/jpeg"),
        ("WEBP", "input.webp", "image/webp"),
    ],
)
def test_guest_can_process_supported_images(
    client,
    fake_model,
    image_format,
    filename,
    content_type,
):
    image_bytes = create_image_bytes(image_format)
    response = client.post(
        "/api/v1/remove-background",
        files={"file": (filename, image_bytes, content_type)},
    )

    assert response.status_code == 202
    data = response.json()
    assert data["status"] == "queued"
    assert data["job_id"]
    assert data["access_token"] == "guest-capability-token"
    assert len(fake_model) == 1


# --------------------------------------------------
# 2. Authenticated Processing Tests
# --------------------------------------------------


def test_authenticated_user_can_process_image(
    client,
    test_app,
    fake_model,
    fake_user,
):
    test_app.dependency_overrides[get_optional_current_user] = lambda: fake_user
    original_bytes = create_image_bytes("PNG")

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("original.png", original_bytes, "image/png")},
    )

    assert response.status_code == 202
    data = response.json()
    assert data["status"] == "queued"
    assert data["job_id"]
    assert "access_token" not in data
    assert len(fake_model) == 1


def test_authenticated_user_receives_image_id(
    client,
    test_app,
    fake_model,
    fake_user,
):
    test_app.dependency_overrides[get_optional_current_user] = lambda: fake_user

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("input.png", create_image_bytes(), "image/png")},
    )

    assert response.status_code == 202
    data = response.json()
    assert uuid.UUID(data["job_id"])


# --------------------------------------------------
# 3. Input Validation Tests
# --------------------------------------------------


def test_empty_file_returns_400(client, fake_model):
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("empty.png", b"", "image/png")},
    )
    assert response.status_code == 400
    assert fake_model == []


def test_invalid_image_returns_400(client, fake_model):
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("invalid.png", b"this is not an image", "image/png")},
    )
    assert response.status_code == 400
    assert fake_model == []


def test_unsupported_image_format_returns_415(client, fake_model):
    bmp_bytes = create_image_bytes("BMP")
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("input.bmp", bmp_bytes, "image/bmp")},
    )
    assert response.status_code == 415
    assert fake_model == []


def test_file_exceeding_15mb_returns_413(client, fake_model):
    oversized_data = b"x" * (route_module.MAX_FILE_SIZE + 1)
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("large.png", oversized_data, "image/png")},
    )
    assert response.status_code == 413
    assert fake_model == []


def test_corrupted_image_returns_400(client, fake_model):
    valid_image = create_image_bytes("PNG")
    corrupted_image = valid_image[:30]
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("corrupted.png", corrupted_image, "image/png")},
    )
    assert response.status_code == 400
    assert fake_model == []


# --------------------------------------------------
# 4. Staging & Queue Failure Tests
# --------------------------------------------------


def test_staging_failure_returns_500(client, monkeypatch):
    monkeypatch.setattr(
        route_module,
        "stage_and_create_job",
        Mock(side_effect=RuntimeError("Disk error")),
    )
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("input.png", create_image_bytes(), "image/png")},
    )
    assert response.status_code == 500


def test_queue_failure_returns_503_and_cleans_up(client, fake_model, monkeypatch):
    cleanup_mock = Mock()
    monkeypatch.setattr(route_module, "cleanup_failed_submission", cleanup_mock)
    monkeypatch.setattr(
        route_module.process_background_removal,
        "apply_async",
        Mock(side_effect=ConnectionError("Redis down")),
    )

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("input.png", create_image_bytes(), "image/png")},
    )
    assert response.status_code == 503
    cleanup_mock.assert_called_once()


# --------------------------------------------------
# 5. Guest Isolation
# --------------------------------------------------


def test_guest_processing_never_persists_image(client, fake_model):
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("guest.png", create_image_bytes(), "image/png")},
    )
    assert response.status_code == 202
    assert "X-Image-ID" not in response.headers
    assert response.json()["access_token"] == "guest-capability-token"
