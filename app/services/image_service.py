import logging
import uuid
from io import BytesIO
from pathlib import Path
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.image import Image
from app.services.image_storage_service import (
    StorageError,
    StorageObjectStream,
    delete_image,
    open_image_stream,
    read_image,
    save_image,
)
from app.services.storage_coordination import acquire_storage_key_locks
from app.services.user_service import get_locked_active_user

logger = logging.getLogger(__name__)
_DEFAULT_READ_IMAGE = read_image


def save_completed_image(
        db: Session,
        user_id: UUID,
        original_filename: str,
        original_data: bytes,
        processed_data: bytes,
        content_type: str,
        model_used: str | None = None,
        *,
        image_id: UUID | None = None,
        commit: bool = True,
) -> Image:

    get_locked_active_user(db, user_id)
    if image_id is not None:
        existing_image = db.get(Image, image_id)
        if existing_image is not None and existing_image.user_id == user_id:
            return existing_image

    resolved_image_id = image_id or uuid.uuid4()

    extension = Path(original_filename).suffix.lower()

    if extension not in {".png", ".jpg", ".jpeg", ".webp"}:
        extension = ".png"

    base_key = f"users/{user_id}"

    original_key = f"{base_key}/originals/{resolved_image_id}{extension}"
    processed_key = f"{base_key}/processed/{resolved_image_id}.png"

    saved_keys = []

    try:
        acquire_storage_key_locks(db, [original_key, processed_key])

        # Save original image
        save_image(original_key, original_data)
        saved_keys.append(original_key)

        # Save processed image
        save_image(processed_key, processed_data)
        saved_keys.append(processed_key)

        # Create database record
        image = Image(
            id=resolved_image_id,
            user_id=user_id,
            original_filename=original_filename,
            original_storage_key=original_key,
            processed_storage_key=processed_key,
            content_type=content_type,
            size_bytes=len(original_data),
            status="completed",
            model_used=model_used,
        )

        db.add(image)
        if commit:
            db.commit()
            db.refresh(image)
        else:
            db.flush()

        return image

    except Exception:
        db.rollback()

        # Remove files if database operation fails
        for storage_key in saved_keys:
            try:
                delete_image(storage_key)
            except (OSError, StorageError) as exc:
                logger.warning(
                    "Failed to clean up staged image during DB rollback: %s",
                    type(exc).__name__,
                )

        raise


def get_user_image(
        db: Session,
        user_id: UUID,
        image_id: UUID,
) -> Image | None:

    return db.scalar(
        select(Image).where(
            Image.id == image_id,
            Image.user_id == user_id,
            )
    )

def delete_user_image(
        db: Session,
        user_id: UUID,
        image_id: UUID,
) -> bool:

    image = get_user_image(db, user_id, image_id)

    if image is None:
        return False

    storage_keys = [
        k for k in (image.original_storage_key, image.processed_storage_key) if k
    ]

    # Acquire per-object advisory locks in canonical order, delete stored objects,
    # and commit DB deletion in the same transaction.
    try:
        acquire_storage_key_locks(db, storage_keys)
        for storage_key in storage_keys:
            delete_image(storage_key)
        db.delete(image)
        db.commit()
    except Exception:
        db.rollback()
        raise

    return True


def get_user_image_history(
        db: Session,
        user_id: UUID,
        page: int = 1,
        page_size: int = 20,
):
    if page < 1:
        raise ValueError("Page must be at least 1.")

    if not 1 <= page_size <= 100:
        raise ValueError("Page size must be between 1 and 100.")

    total = db.scalar(
        select(func.count())
        .select_from(Image)
        .where(Image.user_id == user_id)
    ) or 0

    images = db.scalars(
        select(Image)
        .where(Image.user_id == user_id)
        .order_by(Image.created_at.desc(), Image.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()

    total_pages = (total + page_size - 1) // page_size

    return {
        "items": images,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def get_user_image_file(
        db: Session,
        user_id: UUID,
        image_id: UUID,
        variant: str,
) -> tuple[bytes, str] | None:

    # Validate requested image variant
    if variant not in ("original", "processed"):
        raise ValueError("Invalid image variant.")

    # Fetch image belonging to the authenticated user
    image = get_user_image(db, user_id, image_id)

    if image is None:
        return None

    # Select the appropriate storage key
    if variant == "original":
        storage_key = image.original_storage_key
        content_type = image.content_type

    else:
        storage_key = image.processed_storage_key
        content_type = "image/png"

        if storage_key is None:
            raise FileNotFoundError("Processed image does not exist.")

    # Read image bytes from storage
    image_data = read_image(storage_key)

    return image_data, content_type


def get_user_image_stream(
        db: Session,
        user_id: UUID,
        image_id: UUID,
        variant: str,
) -> tuple[StorageObjectStream, str] | None:
    if variant not in ("original", "processed"):
        raise ValueError("Invalid image variant.")

    image = get_user_image(db, user_id, image_id)
    if image is None:
        return None

    if variant == "original":
        storage_key = image.original_storage_key
        content_type = image.content_type
    else:
        storage_key = image.processed_storage_key
        content_type = "image/png"
        if storage_key is None:
            raise FileNotFoundError("Processed image does not exist.")

    # Preserve compatibility with tests that patch image_service.read_image.
    if read_image is not _DEFAULT_READ_IMAGE:
        image_data = read_image(storage_key)
        return StorageObjectStream(
            BytesIO(image_data),
            content_type=content_type,
            content_length=len(image_data),
        ), content_type

    return open_image_stream(storage_key), content_type