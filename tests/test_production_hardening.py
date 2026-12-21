"""Regression tests for FE-36 production OpenAPI, metrics auth, and config hardening."""

from fastapi.testclient import TestClient
import pytest

from app.core.config import Settings, settings
from app.main import create_app


def _make_prod_settings(**overrides) -> Settings:
    base = {
        "_env_file": None,
        "DB_PASSWORD": "test-db-password",
        "JWT_SECRET_KEY": "prod-secret-key-with-more-than-32-characters",
        "ENVIRONMENT": "production",
        "FRONTEND_ORIGINS": "https://app.example.com",
        "METRICS_ENABLED": True,
        "METRICS_AUTH_TOKEN": "prod-metrics-secret-token",
        "STORAGE_BACKEND": "local",
        "RATE_LIMIT_STORAGE_URI": "memory://",
    }
    base.update(overrides)
    return Settings(**base)


def test_openapi_docs_enabled_in_dev_and_test_disabled_in_production():
    dev_app = create_app(_make_prod_settings(ENVIRONMENT="development", METRICS_AUTH_TOKEN=None))
    dev_client = TestClient(dev_app)
    assert dev_client.get("/docs").status_code == 200
    assert dev_client.get("/redoc").status_code == 200
    assert dev_client.get("/openapi.json").status_code == 200

    prod_app = create_app(_make_prod_settings())
    prod_client = TestClient(prod_app)
    assert prod_client.get("/docs").status_code == 404
    assert prod_client.get("/redoc").status_code == 404
    assert prod_client.get("/openapi.json").status_code == 404

    override_app = create_app(_make_prod_settings(ENABLE_API_DOCS_IN_PRODUCTION=True))
    override_client = TestClient(override_app)
    assert override_client.get("/openapi.json").status_code == 200


def test_production_startup_fails_closed_for_missing_metrics_token_or_weak_secrets():
    with pytest.raises(ValueError, match="METRICS_AUTH_TOKEN"):
        with TestClient(create_app(_make_prod_settings(METRICS_AUTH_TOKEN=None))):
            pass

    with pytest.raises(ValueError, match="JWT_SECRET_KEY"):
        with TestClient(create_app(_make_prod_settings(JWT_SECRET_KEY="short"))):
            pass

    with pytest.raises(ValueError, match="JWT_SECRET_KEY"):
        with TestClient(create_app(_make_prod_settings(JWT_SECRET_KEY="change-me-" + "x" * 30))):
            pass

    with pytest.raises(ValueError, match="FRONTEND_ORIGINS"):
        with TestClient(create_app(_make_prod_settings(FRONTEND_ORIGINS="*"))):
            pass

    with TestClient(create_app(_make_prod_settings())) as ok_client:
        assert ok_client.get("/health").status_code == 200


def test_metrics_endpoint_auth_and_production_fail_closed(monkeypatch):
    monkeypatch.setattr(settings, "METRICS_ENABLED", True)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "METRICS_AUTH_TOKEN", None)

    client = TestClient(create_app(settings))
    res_missing_cfg = client.get("/metrics")
    assert res_missing_cfg.status_code == 503

    monkeypatch.setattr(settings, "METRICS_AUTH_TOKEN", "secret-metrics-token")
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok_res = client.get("/metrics", headers={"Authorization": "Bearer secret-metrics-token"})
    assert ok_res.status_code == 200
    assert "bgremove_" in ok_res.text

    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "METRICS_AUTH_TOKEN", None)
    assert client.get("/metrics").status_code == 200


def test_multiple_app_instances_isolate_docs_and_metrics_settings():
    dev_app = create_app(_make_prod_settings(ENVIRONMENT="development", METRICS_AUTH_TOKEN=None))
    prod_app = create_app(_make_prod_settings(ENVIRONMENT="production", METRICS_AUTH_TOKEN="prod-token"))

    dev_client = TestClient(dev_app)
    prod_client = TestClient(prod_app)

    assert dev_client.get("/openapi.json").status_code == 200
    assert prod_client.get("/openapi.json").status_code == 404

    assert dev_client.get("/metrics").status_code == 200
    assert prod_client.get("/metrics").status_code == 401
    assert prod_client.get("/metrics", headers={"Authorization": "Bearer prod-token"}).status_code == 200


def test_password_reset_celery_task_registered_and_handles_retries(monkeypatch, isolated_sqlite_db):
    from unittest.mock import MagicMock, patch
    from uuid import uuid4
    from fastapi import BackgroundTasks
    from starlette.requests import Request
    from app.api.routes import auth as auth_routes
    from app.models.password_reset_token import PasswordResetToken
    from app.models.user import User
    from app.schemas.auth import PasswordResetRequest
    from app.services.password_reset_service import PasswordResetDelivery, PasswordResetEmailDeliveryError
    from app.worker.celery_app import celery_app
    from app.worker.tasks import deliver_password_reset_email_task

    assert "app.worker.tasks.deliver_password_reset_email_task" in celery_app.tasks

    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@example.com")
    monkeypatch.setattr(settings, "CELERY_BROKER_URL", "redis://127.0.0.1:6379/0")

    delivery = PasswordResetDelivery(token_id=uuid4(), email="user@example.com", otp="654321")
    req = Request({"type": "http", "method": "POST", "path": "/auth/forgot-password", "headers": []})
    bg = BackgroundTasks()

    with isolated_sqlite_db() as db, patch(
        "app.api.routes.auth.request_password_reset", return_value=delivery
    ), patch.object(deliver_password_reset_email_task, "apply_async") as mock_apply:
        res = auth_routes.forgot_password(req, PasswordResetRequest(email="user@example.com"), bg, db)
    assert res == {"message": auth_routes.PASSWORD_RESET_MESSAGE}
    mock_apply.assert_called_once()
    assert len(bg.tasks) == 0

    # Verify retry exhaustion invalidates the token cleanly
    with isolated_sqlite_db() as db:
        u = User(name="Reset User", email="retry_reset@example.com", password_hash="hash")
        db.add(u)
        db.commit()
        db.refresh(u)
        from datetime import datetime, timedelta, timezone
        tok = PasswordResetToken(
            user_id=u.id,
            token_hash="h" * 64,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        db.add(tok)
        db.commit()
        db.refresh(tok)
        tok_id = str(tok.id)

    monkeypatch.setattr("app.worker.tasks.SessionLocal", isolated_sqlite_db)
    with patch(
        "app.services.password_reset_service.send_password_reset_email",
        side_effect=PasswordResetEmailDeliveryError("smtp down"),
    ):
        deliver_password_reset_email_task.push_request(retries=3)
        try:
            out = deliver_password_reset_email_task.run(tok_id, "retry_reset@example.com", "999999")
        finally:
            deliver_password_reset_email_task.pop_request()
    assert out == {"status": "failed"}

    with isolated_sqlite_db() as db:
        refreshed = db.get(PasswordResetToken, tok.id)
        assert refreshed is not None and refreshed.consumed_at is not None
