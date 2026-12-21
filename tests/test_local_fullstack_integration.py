import io
import logging
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.database import Base, get_db
from app.main import app as main_app
from app.models.image import Image as ImageModel
from app.models.processing_job import ProcessingJob
from app.services import image_storage_service
from app.services import password_reset_service
from app.worker import tasks as worker_tasks


def _make_png_bytes(width: int = 64, height: int = 64) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color=(240, 240, 240))
    for x in range(16, 48):
        for y in range(16, 48):
            img.putpixel((x, y), (20, 90, 200))
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def integration_env(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)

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


def test_real_inspyrenet_full_authenticated_lifecycle_and_cleanup(integration_env, monkeypatch):
    """
    End-to-end local integration using real FastAPI routes, JWT auth,
    isolated SQLite DB, LocalFilesystemStorage, and real InSPyReNet CPU inference.
    Only Celery broker transport is bridged synchronously via apply_async -> .run().
    """
    SessionFactory, storage_root = integration_env

    enqueued_job_ids: list[str] = []

    def _capture_apply_async(*, args, task_id, **_kwargs):
        enqueued_job_ids.append(args[0])
        return SimpleNamespace(id=task_id)

    monkeypatch.setattr(
        "app.api.routes.remove_background.process_background_removal.apply_async",
        _capture_apply_async,
    )

    with TestClient(main_app) as client:
        # 1. Register & login owner + second user
        owner_reg = client.post(
            "/auth/register",
            json={"name": "Owner", "email": "owner-e2e@example.com", "password": "StrongPassword123!"},
        )
        assert owner_reg.status_code == 201
        owner_login = client.post(
            "/auth/login",
            headers={"Origin": "http://localhost:5173"},
            json={"email": "owner-e2e@example.com", "password": "StrongPassword123!"},
        )
        assert owner_login.status_code == 200
        owner_token = owner_login.json()["access_token"]
        owner_headers = {"Authorization": f"Bearer {owner_token}"}

        other_reg = client.post(
            "/auth/register",
            json={"name": "Other", "email": "other-e2e@example.com", "password": "StrongPassword123!"},
        )
        assert other_reg.status_code == 201
        other_login = client.post(
            "/auth/login",
            headers={"Origin": "http://localhost:5173"},
            json={"email": "other-e2e@example.com", "password": "StrongPassword123!"},
        )
        other_headers = {"Authorization": f"Bearer {other_login.json()['access_token']}"}

        # 2. Submit background-removal job (real InSPyReNet CPU inference executes)
        upload_resp = client.post(
            "/api/v1/remove-background",
            headers=owner_headers,
            files={"file": ("subject.png", _make_png_bytes(), "image/png")},
        )
        assert upload_resp.status_code == 202
        job_id = upload_resp.json()["job_id"]
        assert enqueued_job_ids == [job_id]

        # Execute worker task after mark_job_queued has committed status='queued'
        worker_res = worker_tasks.process_background_removal.run(job_id)
        assert worker_res["status"] == "completed"

        # 3. Poll status -> completed
        status_resp = client.get(f"/api/v1/jobs/{job_id}", headers=owner_headers)
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["status"] == "completed"
        image_id = status_data["image_id"]
        assert image_id is not None

        # 4. Retrieve result -> valid RGBA transparent PNG + X-Image-ID
        result_resp = client.get(status_data["result_url"], headers=owner_headers)
        assert result_resp.status_code == 200
        assert result_resp.headers.get("X-Image-ID") == image_id
        with Image.open(io.BytesIO(result_resp.content)) as out_img:
            assert out_img.format == "PNG"
            assert out_img.mode == "RGBA"
            assert out_img.size == (64, 64)

        # 5. Cross-user isolation -> 404
        assert client.get(f"/api/v1/jobs/{job_id}", headers=other_headers).status_code == 404
        assert client.get(f"/api/v1/jobs/{job_id}/result", headers=other_headers).status_code == 404
        assert client.get(f"/images/{image_id}/processed", headers=other_headers).status_code == 404

        # 6. Verify DB records and local storage artifacts exist, then delete image
        with SessionFactory() as db:
            job_row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == uuid.UUID(job_id)))
            img_row = db.scalar(select(ImageModel).where(ImageModel.id == uuid.UUID(image_id)))
            assert job_row is not None and img_row is not None
            processed_path = storage_root / img_row.processed_storage_key
            original_path = storage_root / img_row.original_storage_key
            assert processed_path.is_file()
            assert original_path.is_file()

        del_resp = client.delete(f"/images/{image_id}", headers=owner_headers)
        assert del_resp.status_code == 200
        assert not processed_path.exists()
        assert not original_path.exists()


def test_password_reset_smtp_sink_and_log_redaction(integration_env, monkeypatch, caplog):
    sent_messages: list[dict[str, str]] = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=10):
            self.host = host
            self.port = port

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def ehlo(self):
            pass

        def starttls(self, context=None):
            pass

        def login(self, user, password):
            pass

        def send_message(self, msg):
            sent_messages.append({"to": msg["To"], "subject": msg["Subject"], "body": msg.get_content()})

    monkeypatch.setattr(settings, "SMTP_HOST", "127.0.0.1")
    monkeypatch.setattr(settings, "SMTP_PORT", 1025)
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@example.com")
    monkeypatch.setattr(settings, "SMTP_USE_STARTTLS", False)
    monkeypatch.setattr(settings, "SMTP_USE_SSL", False)
    monkeypatch.setattr(password_reset_service.smtplib, "SMTP", FakeSMTP)

    with TestClient(main_app) as client:
        client.post(
            "/auth/register",
            json={"name": "ResetUser", "email": "reset-e2e@example.com", "password": "OldPassword123!"},
        )
        with caplog.at_level(logging.INFO):
            resp = client.post("/auth/forgot-password", json={"email": "reset-e2e@example.com"})
        assert resp.status_code == 202
        assert len(sent_messages) == 1
        body = sent_messages[0]["body"]
        import re

        match = re.search(r"\b(\d{6})\b", body)
        assert match is not None
        otp = match.group(1)
        assert otp not in resp.text
        assert otp not in caplog.text

        reset_resp = client.post(
            "/auth/reset-password",
            json={"email": "reset-e2e@example.com", "otp": otp, "newPassword": "NewPassword123!"},
        )
        assert reset_resp.status_code == 200

        login_resp = client.post(
            "/auth/login",
            headers={"Origin": "http://localhost:5173"},
            json={"email": "reset-e2e@example.com", "password": "NewPassword123!"},
        )
        assert login_resp.status_code == 200
