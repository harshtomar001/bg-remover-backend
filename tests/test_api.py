from io import BytesIO
from types import SimpleNamespace
import uuid
from fastapi.testclient import TestClient
from PIL import Image
from app.main import app
from app.api.routes import remove_background as remove_bg_route


client = TestClient(app)


def create_test_image(format="PNG"):
    image = Image.new("RGB", (100, 100), color="red")
    buffer = BytesIO()
    image.save(buffer, format=format)
    buffer.seek(0)
    return buffer


def test_root_endpoint():
    response = client.get("/")

    assert response.status_code == 200


def test_health_endpoint():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "healthy"


def test_empty_upload():
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("empty.png", b"", "image/png")}
    )

    assert response.status_code == 400


def test_invalid_image():
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("invalid.png", b"not an image", "image/png")}
    )

    assert response.status_code == 400


def test_unsupported_image_format():
    bmp_image = create_test_image("BMP")

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("image.bmp", bmp_image, "image/bmp")}
    )

    assert response.status_code == 415


def test_file_size_limit():
    
    large_file = b"x" * (15 * 1024 * 1024 + 1)

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("large.png", large_file, "image/png")}
    )

    assert response.status_code == 413


def test_successful_background_removal(monkeypatch):
    job_id = uuid.uuid4()
    fake_job = SimpleNamespace(
        id=job_id,
        status="pending",
        input_storage_key=f"guests/{job_id}/original.png",
    )
    monkeypatch.setattr(
        remove_bg_route,
        "stage_and_create_job",
        lambda *_args, **_kwargs: (fake_job, "guest-token"),
    )
    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        lambda args, task_id: SimpleNamespace(id=task_id),
    )
    monkeypatch.setattr(
        remove_bg_route,
        "mark_job_queued",
        lambda _db, job, _task_id: setattr(job, "status", "queued") or job,
    )

    test_image = create_test_image()

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("test.png", test_image, "image/png")}
    )

    assert response.status_code == 202
    data = response.json()
    assert data["job_id"] == str(job_id)
    assert data["status"] == "queued"
    assert data["access_token"] == "guest-token"