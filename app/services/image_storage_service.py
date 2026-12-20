import os
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from app.core.config import settings
from app.services.local_storage import LocalFilesystemStorage
from app.services.s3_storage import S3ObjectStorage
from app.services.storage_interface import (
    StorageError,
    StorageInterface,
    StorageObjectStream,
    infer_content_type,
)

STORAGE_ROOT = Path(settings.STORAGE_ROOT).resolve()

_local_storage = LocalFilesystemStorage(lambda: Path(STORAGE_ROOT).resolve())
_s3_storage_cache: tuple[tuple[object, ...], S3ObjectStorage] | None = None


def _s3_cache_key() -> tuple[object, ...]:
    return (
        settings.S3_BUCKET,
        settings.S3_REGION,
        settings.S3_ENDPOINT_URL,
        settings.S3_ACCESS_KEY_ID,
        settings.S3_SECRET_ACCESS_KEY,
        settings.S3_SESSION_TOKEN,
        settings.S3_PREFIX,
        settings.S3_ADDRESSING_STYLE,
        settings.S3_CONNECT_TIMEOUT_SECONDS,
        settings.S3_READ_TIMEOUT_SECONDS,
        settings.S3_MAX_ATTEMPTS,
    )


def get_storage() -> StorageInterface:
    """Return the configured StorageInterface implementation, reusing clients per process."""
    global _s3_storage_cache

    backend = settings.STORAGE_BACKEND
    if backend == "local":
        return _local_storage

    if backend == "s3":
        cache_key = _s3_cache_key()
        if _s3_storage_cache is None or _s3_storage_cache[0] != cache_key:
            instance = S3ObjectStorage(
                bucket=settings.S3_BUCKET or "",
                region=settings.S3_REGION,
                endpoint_url=settings.S3_ENDPOINT_URL,
                access_key_id=settings.S3_ACCESS_KEY_ID,
                secret_access_key=settings.S3_SECRET_ACCESS_KEY,
                session_token=settings.S3_SESSION_TOKEN,
                prefix=settings.S3_PREFIX,
                addressing_style=settings.S3_ADDRESSING_STYLE,
                connect_timeout=settings.S3_CONNECT_TIMEOUT_SECONDS,
                read_timeout=settings.S3_READ_TIMEOUT_SECONDS,
                readiness_timeout=settings.S3_READINESS_TIMEOUT_SECONDS,
                max_attempts=settings.S3_MAX_ATTEMPTS,
            )
            _s3_storage_cache = (cache_key, instance)
        return _s3_storage_cache[1]

    raise ValueError(f"Unsupported STORAGE_BACKEND: {backend}")


def reset_storage_cache() -> None:
    """Reset cached S3 storage instance (intended for isolated unit tests)."""
    global _s3_storage_cache
    _s3_storage_cache = None


def get_storage_path(storage_key: str) -> Path:
    """Resolve a local filesystem path for local storage callers and legacy tests."""
    return _local_storage.resolve_path(storage_key)


def save_image(
    storage_key: str,
    image_data: bytes,
    *,
    content_type: str | None = None,
) -> Path | str:
    """Save image bytes via the active storage backend."""
    resolved_content_type = infer_content_type(storage_key, content_type)
    storage = get_storage()
    key = storage.save_bytes(storage_key, image_data, content_type=resolved_content_type)
    if isinstance(storage, LocalFilesystemStorage):
        return storage.resolve_path(key)
    return key


def save_image_stream(
    storage_key: str,
    fileobj: BinaryIO,
    *,
    content_type: str | None = None,
) -> Path | str:
    """Save a binary image stream via the active storage backend."""
    resolved_content_type = infer_content_type(storage_key, content_type)
    storage = get_storage()
    key = storage.save_fileobj(storage_key, fileobj, content_type=resolved_content_type)
    if isinstance(storage, LocalFilesystemStorage):
        return storage.resolve_path(key)
    return key


def read_image(storage_key: str) -> bytes:
    """Read image bytes from the active storage backend."""
    return get_storage().read_bytes(storage_key)


def open_image_stream(
    storage_key: str,
    *,
    chunk_size: int = 65536,
) -> StorageObjectStream:
    """Open a streaming reader for the given logical storage key."""
    return get_storage().open_stream(storage_key, chunk_size=chunk_size)


def delete_image(storage_key: str) -> bool:
    """Delete an image object idempotently via the active storage backend."""
    return get_storage().delete_object(storage_key)


def image_exists(storage_key: str) -> bool:
    """Check whether an image object exists via the active storage backend."""
    return get_storage().exists(storage_key)


def delete_user_images(user_id: UUID) -> bool:
    """Delete all stored objects belonging to a user prefix."""
    if not isinstance(user_id, UUID):
        raise ValueError("user_id must be a valid UUID.")
    return get_storage().delete_prefix(f"users/{user_id}")


def delete_user_assets(user_id: UUID) -> bool:
    """Delete all persisted images and staged jobs belonging to a user."""
    if not isinstance(user_id, UUID):
        raise ValueError("user_id must be a valid UUID.")

    storage = get_storage()
    deleted_any = False
    try:
        for prefix in (f"users/{user_id}", f"jobs/{user_id}"):
            deleted_any = storage.delete_prefix(prefix) or deleted_any
    except (OSError, StorageError) as exc:
        raise StorageError("Failed to delete user assets.") from exc
    return deleted_any


__all__ = [
    "STORAGE_ROOT",
    "StorageError",
    "StorageInterface",
    "StorageObjectStream",
    "LocalFilesystemStorage",
    "S3ObjectStorage",
    "get_storage",
    "reset_storage_cache",
    "get_storage_path",
    "save_image",
    "save_image_stream",
    "read_image",
    "open_image_stream",
    "delete_image",
    "image_exists",
    "delete_user_images",
    "delete_user_assets",
]
