from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.image import Image as ImageRecord
from app.models.processing_job import ProcessingJob
from app.models.user import User
from app.schemas.user import UserUpdate
from app.services.image_storage_service import delete_user_assets
from app.services.storage_coordination import acquire_storage_key_locks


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
        if getattr(getattr(db.bind, "dialect", None), "name", "") == "postgresql":
            user_keys: list[str] = []
            for orig_key, proc_key in db.execute(
                select(ImageRecord.original_storage_key, ImageRecord.processed_storage_key).where(
                    ImageRecord.user_id == locked_user.id
                )
            ):
                if orig_key:
                    user_keys.append(orig_key)
                if proc_key:
                    user_keys.append(proc_key)
            for in_key, out_key in db.execute(
                select(ProcessingJob.input_storage_key, ProcessingJob.processed_storage_key).where(
                    ProcessingJob.user_id == locked_user.id
                )
            ):
                if in_key:
                    user_keys.append(in_key)
                if out_key:
                    user_keys.append(out_key)

            acquire_storage_key_locks(db, user_keys)
        delete_user_assets(locked_user.id)
        db.delete(locked_user)
        db.commit()
    except Exception:
        db.rollback()
        raise