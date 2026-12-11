import io
import uuid
import warnings
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api.dependencies import get_optional_current_user
from app.api.routes import remove_background as route_module
from app.db.database import get_db


def _create_synthetic_png(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    image = Image.new("RGB", (width, height), color=(10, 20, 30))
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class _SpyEnqueue:
    def __init__(self) -> None:
        self.called = False

    def apply_async(self, args, task_id):
        self.called = True
        return SimpleNamespace(id=task_id)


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
def spy_model(monkeypatch):
    spy = _SpyEnqueue()
    monkeypatch.setattr(
        route_module,
        "stage_and_create_job",
        lambda *_args, **kwargs: (
            SimpleNamespace(
                id=uuid.uuid4(),
                status="pending",
                input_storage_key="guests/fake/original.png",
            ),
            None if kwargs.get("user_id") is not None else "guest-token",
        ),
    )
    monkeypatch.setattr(
        route_module.process_background_removal,
        "apply_async",
        spy.apply_async,
    )
    monkeypatch.setattr(
        route_module,
        "mark_job_queued",
        lambda _db, job, _task_id: setattr(job, "status", "queued") or job,
    )
    return spy


# --------------------------------------------------
# Dimension Boundary & Rejection Tests
# --------------------------------------------------


def test_max_width_4096_accepted(client, spy_model):
    image_bytes = _create_synthetic_png(4096, 1)

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("wide.png", image_bytes, "image/png")},
    )

    assert response.status_code == 202
    assert spy_model.called is True


def test_max_height_4096_accepted(client, spy_model):
    image_bytes = _create_synthetic_png(1, 4096)

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("tall.png", image_bytes, "image/png")},
    )

    assert response.status_code == 202
    assert spy_model.called is True


def test_width_4097_rejected_before_inference(client, spy_model):
    image_bytes = _create_synthetic_png(4097, 1)

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("too_wide.png", image_bytes, "image/png")},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Image dimensions must not exceed 4096×4096 pixels"
    assert spy_model.called is False


def test_height_4097_rejected_before_inference(client, spy_model):
    image_bytes = _create_synthetic_png(1, 4097)

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("too_tall.png", image_bytes, "image/png")},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Image dimensions must not exceed 4096×4096 pixels"
    assert spy_model.called is False


def test_oversized_image_is_not_persisted_for_authenticated_user(
    test_app,
    client,
    spy_model,
    monkeypatch,
):
    fake_user = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    test_app.dependency_overrides[get_optional_current_user] = lambda: fake_user

    stage_mock = Mock(side_effect=AssertionError("Oversized image must not be staged"))
    monkeypatch.setattr(route_module, "stage_and_create_job", stage_mock)

    image_bytes = _create_synthetic_png(4097, 10)
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("too_wide.png", image_bytes, "image/png")},
    )

    assert response.status_code == 400
    assert spy_model.called is False
    stage_mock.assert_not_called()


# --------------------------------------------------
# Decompression-Bomb Warning & Error Tests
# --------------------------------------------------


def test_decompression_bomb_warning_returns_safe_400(
    test_app,
    client,
    spy_model,
    monkeypatch,
):
    fake_user = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    test_app.dependency_overrides[get_optional_current_user] = lambda: fake_user

    stage_mock = Mock()
    monkeypatch.setattr(route_module, "stage_and_create_job", stage_mock)

    def _warn_decompression_bomb(*_args, **_kwargs):
        warnings.warn(
            "Image size (999999999 pixels) exceeds limit of 89478485 pixels, could be decompression bomb DOS attack.",
            Image.DecompressionBombWarning,
        )
        raise AssertionError("Should have raised DecompressionBombWarning as error")

    monkeypatch.setattr(route_module.Image, "open", _warn_decompression_bomb)

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("bomb.png", b"fake-png-bytes", "image/png")},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail == "Image exceeds safe decompression limits."
    assert "999999999" not in detail
    assert "DOS attack" not in detail
    assert spy_model.called is False
    stage_mock.assert_not_called()


def test_decompression_bomb_error_returns_safe_400(
    test_app,
    client,
    spy_model,
    monkeypatch,
):
    fake_user = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    test_app.dependency_overrides[get_optional_current_user] = lambda: fake_user

    stage_mock = Mock()
    monkeypatch.setattr(route_module, "stage_and_create_job", stage_mock)

    def _raise_decompression_bomb(*_args, **_kwargs):
        raise Image.DecompressionBombError(
            "Image size (888888888 pixels) exceeds limit of 178956970 pixels."
        )

    monkeypatch.setattr(route_module.Image, "open", _raise_decompression_bomb)

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("bomb.png", b"fake-png-bytes", "image/png")},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail == "Image exceeds safe decompression limits."
    assert "888888888" not in detail
    assert "178956970" not in detail
    assert spy_model.called is False
    stage_mock.assert_not_called()


def test_global_max_image_pixels_not_mutated(client, spy_model):
    original_max_pixels = Image.MAX_IMAGE_PIXELS
    _ = client.post(
        "/api/v1/remove-background",
        files={"file": ("too_wide.png", _create_synthetic_png(4097, 1), "image/png")},
    )
    assert Image.MAX_IMAGE_PIXELS == original_max_pixels
