from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.user import User
from app.schemas.user import UserUpdate
from app.services.image_storage_service import delete_user_assets


class UserUnavailableError(ValueError):
    """Raised when an account cannot safely perform authenticated work."""


def get_locked_active_user(db: Session, user_id: UUID) -> User:
    user = db.scalar(
        select(User)
        .where(User.id == user_id, User.is_active.is_(True))
        .with_for_update()
    )
    if user is None:
        raise UserUnavailableError("Account is no longer available.")
    return user


def get_user_profile(user: User) -> User:
    return user


def update_user_profile(
        db: Session,
        user: User,
        user_data: UserUpdate,
) -> User:

    user.name = user_data.name.strip()

    db.commit()
    db.refresh(user)

    return user


def delete_user_account(
        db: Session,
        user: User,
) -> None:
    try:
        locked_user = get_locked_active_user(db, user.id)
        delete_user_assets(locked_user.id)
        db.delete(locked_user)
        db.commit()
    except Exception:
        db.rollback()
        raise