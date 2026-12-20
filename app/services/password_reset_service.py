import hashlib
import hmac
import logging
import secrets
import smtplib
import ssl
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_password
from app.db.database import SessionLocal
from app.models.password_reset_token import PasswordResetToken
from app.models.refresh_session import RefreshSession
from app.models.user import User

logger = logging.getLogger(__name__)

RESET_CODE_TTL = timedelta(minutes=10)
MAX_RESET_ATTEMPTS = 5


class PasswordResetEmailDeliveryError(Exception):
    pass


@dataclass(frozen=True)
class PasswordResetDelivery:
    token_id: UUID
    email: str
    otp: str


def _token_digest(user_id: object, otp: str) -> str:
    message = f"password-reset:{user_id}:{otp}".encode("utf-8")
    return hmac.new(settings.JWT_SECRET_KEY.encode("utf-8"), message, hashlib.sha256).hexdigest()


def send_password_reset_email(email: str, otp: str) -> None:
    message = EmailMessage()
    message["Subject"] = "Your BGRemove password reset code"
    message["From"] = settings.SMTP_FROM_EMAIL
    message["To"] = email
    message.set_content(
        f"Your BGRemove password reset code is {otp}. "
        "It expires in 10 minutes and can be used once. "
        "If you did not request this, you can ignore this message."
    )

    try:
        if settings.SMTP_USE_SSL:
            with smtplib.SMTP_SSL(
                settings.SMTP_HOST,
                settings.SMTP_PORT,
                timeout=settings.SMTP_TIMEOUT_SECONDS,
                context=ssl.create_default_context(),
            ) as smtp:
                if settings.SMTP_USERNAME:
                    smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(
                settings.SMTP_HOST,
                settings.SMTP_PORT,
                timeout=settings.SMTP_TIMEOUT_SECONDS,
            ) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
                if settings.SMTP_USERNAME:
                    smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
                smtp.send_message(message)
    except (OSError, smtplib.SMTPException, ssl.SSLError) as exc:
        raise PasswordResetEmailDeliveryError from exc


def request_password_reset(db: Session, email: str) -> PasswordResetDelivery | None:
    normalized_email = email.strip().lower()
    user = db.scalar(
        select(User).where(
            User.email == normalized_email,
            User.is_active.is_(True),
            User.password_hash.is_not(None),
        ).with_for_update()
    )
    if user is None:
        return None

    now = datetime.now(timezone.utc)
    otp = f"{secrets.randbelow(1_000_000):06d}"
    token = PasswordResetToken(
        user_id=user.id,
        token_hash=_token_digest(user.id, otp),
        expires_at=now + RESET_CODE_TTL,
    )
    db.execute(delete(PasswordResetToken).where(PasswordResetToken.user_id == user.id))
    db.add(token)
    db.commit()
    db.refresh(token)
    return PasswordResetDelivery(token.id, normalized_email, otp)


def deliver_password_reset_email(delivery: PasswordResetDelivery) -> None:
    try:
        send_password_reset_email(delivery.email, delivery.otp)
    except PasswordResetEmailDeliveryError:
        with SessionLocal() as db:
            token = db.get(PasswordResetToken, delivery.token_id)
            if token is not None and token.consumed_at is None:
                token.consumed_at = datetime.now(timezone.utc)
                db.commit()
        logger.warning("Password reset email delivery failed.")


def confirm_password_reset(db: Session, email: str, otp: str, new_password: str) -> bool:
    normalized_email = email.strip().lower()
    token = db.scalar(
        select(PasswordResetToken)
        .join(User, User.id == PasswordResetToken.user_id)
        .where(
            User.email == normalized_email,
            User.is_active.is_(True),
            User.password_hash.is_not(None),
            PasswordResetToken.consumed_at.is_(None),
        )
        .order_by(PasswordResetToken.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    now = datetime.now(timezone.utc)
    if token is None:
        return False

    expires_at = token.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if token.attempts >= MAX_RESET_ATTEMPTS or expires_at <= now:
        token.consumed_at = now
        db.commit()
        return False

    if not hmac.compare_digest(token.token_hash, _token_digest(token.user_id, otp)):
        token.attempts += 1
        if token.attempts >= MAX_RESET_ATTEMPTS:
            token.consumed_at = now
        db.commit()
        return False

    user = db.get(User, token.user_id)
    if user is None or not user.is_active or not user.password_hash:
        token.consumed_at = now
        db.commit()
        return False

    token.consumed_at = now
    user.password_hash = hash_password(new_password)
    db.execute(
        update(PasswordResetToken)
        .where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )
    db.execute(
        update(RefreshSession)
        .where(
            RefreshSession.user_id == user.id,
            RefreshSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    db.commit()
    return True
