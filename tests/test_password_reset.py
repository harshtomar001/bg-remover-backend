from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException, Request
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes import auth as auth_routes
from app.core.config import settings
from app.core.security import hash_password, verify_password
from app.db.database import Base
from app.models.password_reset_token import PasswordResetToken
from app.models.refresh_session import RefreshSession
from app.models.user import User
from app.schemas.auth import PasswordResetConfirm, PasswordResetRequest
from app.services.password_reset_service import (
    MAX_RESET_ATTEMPTS,
    PasswordResetDelivery,
    confirm_password_reset,
    deliver_password_reset_email,
    request_password_reset,
)
from app.services.refresh_session_service import create_persistent_session


@pytest.fixture
def db_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    Base.metadata.drop_all(engine)
    engine.dispose()


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/forgot-password",
            "headers": [],
            "client": ("198.51.100.10", 12345),
            "server": ("testserver", 80),
            "scheme": "http",
            "query_string": b"",
        }
    )


def _make_user(db: Session) -> User:
    user = User(
        name="Reset User",
        email="reset@example.com",
        password_hash=hash_password("OldPassword123"),
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _enable_email(monkeypatch) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "no-reply@example.test")


def test_reset_request_stores_only_hash_and_success_invalidates_sessions(db_factory, monkeypatch):
    _enable_email(monkeypatch)
    captured_codes: list[str] = []
    monkeypatch.setattr(
        "app.services.password_reset_service.send_password_reset_email",
        lambda _email, otp: captured_codes.append(otp),
    )

    with db_factory() as db:
        user = _make_user(db)
        create_persistent_session(db, user)
        delivery = request_password_reset(db, user.email)
        assert delivery is not None
        deliver_password_reset_email(delivery)

        token = db.scalar(select(PasswordResetToken).where(PasswordResetToken.user_id == user.id))
        assert token is not None
        assert len(captured_codes) == 1
        assert token.token_hash != captured_codes[0]

        assert confirm_password_reset(db, user.email, captured_codes[0], "NewPassword123")
        db.refresh(user)
        assert verify_password("NewPassword123", user.password_hash)
        session = db.scalar(select(RefreshSession).where(RefreshSession.user_id == user.id))
        assert session is not None and session.revoked_at is not None
        assert not confirm_password_reset(db, user.email, captured_codes[0], "AnotherPassword123")


def test_unknown_email_is_accepted_without_sending_or_storing_token(db_factory, monkeypatch):
    _enable_email(monkeypatch)
    sender = patch("app.services.password_reset_service.send_password_reset_email")
    with db_factory() as db, sender as send_email:
        request_password_reset(db, "missing@example.com")
        send_email.assert_not_called()
        assert db.scalar(select(PasswordResetToken)) is None


def test_reset_code_expires_and_locks_after_maximum_attempts(db_factory, monkeypatch):
    _enable_email(monkeypatch)
    codes: list[str] = []
    monkeypatch.setattr(
        "app.services.password_reset_service.send_password_reset_email",
        lambda _email, otp: codes.append(otp),
    )
    with db_factory() as db:
        user = _make_user(db)
        delivery = request_password_reset(db, user.email)
        assert delivery is not None
        deliver_password_reset_email(delivery)
        wrong_code = "999999" if codes[0] != "999999" else "000000"
        for _ in range(MAX_RESET_ATTEMPTS):
            assert not confirm_password_reset(db, user.email, wrong_code, "NewPassword123")
        assert not confirm_password_reset(db, user.email, codes[0], "NewPassword123")

        delivery = request_password_reset(db, user.email)
        assert delivery is not None
        deliver_password_reset_email(delivery)
        token = db.scalar(select(PasswordResetToken).where(PasswordResetToken.user_id == user.id))
        assert token is not None
        token.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
        assert not confirm_password_reset(db, user.email, codes[1], "NewPassword123")


def test_forgot_password_is_uniform_and_disabled_without_mail_configuration(
    db_factory,
    monkeypatch,
):
    request = _request()
    payload = PasswordResetRequest(email="missing@example.com")

    monkeypatch.setattr(settings, "SMTP_HOST", None)
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", None)
    with db_factory() as db, pytest.raises(HTTPException) as unavailable:
        auth_routes.forgot_password(request, payload, BackgroundTasks(), db)
    assert unavailable.value.status_code == 503

    _enable_email(monkeypatch)
    delivery = PasswordResetDelivery(
        token_id=uuid4(),
        email="missing@example.com",
        otp="123456",
    )
    with db_factory() as db, patch(
        "app.api.routes.auth.request_password_reset"
    ) as request_reset:
        request_reset.return_value = delivery
        background_tasks = BackgroundTasks()
        response = auth_routes.forgot_password(request, payload, background_tasks, db)
    assert response == {"message": auth_routes.PASSWORD_RESET_MESSAGE}
    assert "123456" not in str(response)
    assert len(background_tasks.tasks) == 1
    assert background_tasks.tasks[0].func.__name__ == "deliver_password_reset_email"
    request_reset.assert_called_once_with(db, "missing@example.com")


def test_reset_payload_matches_frontend_camel_case_contract():
    payload = PasswordResetConfirm(
        email="reset@example.com",
        otp="123456",
        newPassword="NewPassword123",
    )
    assert payload.new_password == "NewPassword123"
