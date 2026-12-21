from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO


class StorageError(RuntimeError):
    """Safe storage-layer error that does not expose internal paths, buckets, or secrets."""


_EXTENSION_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def infer_content_type(storage_key: str, content_type: str | None = None) -> str:
    if content_type and content_type.strip():
        return content_type.strip()
    suffix = PurePosixPath(storage_key).suffix.lower()
    return _EXTENSION_CONTENT_TYPES.get(suffix, "application/octet-stream")


def validate_storage_key(storage_key: str) -> str:
    """
    Validate and normalize a logical storage key.

    Rejects empty strings, null bytes, backslashes, absolute paths,
    and path-traversal segments so both local and S3 backends enforce
    strict key containment.
    """
    if not storage_key or not isinstance(storage_key, str):
        raise ValueError("Storage key must be a non-empty string.")

    if "\x00" in storage_key:
        raise ValueError("Storage key contains invalid null byte.")

    if "\\" in storage_key:
        raise ValueError("Backslashes are not allowed in storage keys.")

    if storage_key.startswith("/"):
        raise ValueError("Absolute storage paths are not allowed.")

    if Path(storage_key).is_absolute() or PurePosixPath(storage_key).is_absolute():
        raise ValueError("Absolute storage paths are not allowed.")

    # Reject Windows drive-letter prefixes such as "C:foo" even when relative.
    if len(storage_key) >= 2 and storage_key[1] == ":" and storage_key[0].isalpha():
        raise ValueError("Absolute storage paths are not allowed.")

    parts = storage_key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        if ".." in parts:
            raise ValueError("Path traversal is not allowed.")
        raise ValueError("Storage key contains invalid path segments.")

    return "/".join(parts)


class StorageObjectStream:
    """Stream wrapper guaranteeing underlying file or S3 StreamingBody closure."""

    def __init__(
        self,
        body: object,
        *,
        content_type: str | None = None,
        content_length: int | None = None,
    ) -> None:
        self._body = body
        self.content_type = content_type
        self.content_length = content_length
        self._closed = False

    def iter_chunks(self, chunk_size: int = 65536) -> Iterator[bytes]:
        try:
            iter_chunks_fn = getattr(self._body, "iter_chunks", None)
            if callable(iter_chunks_fn):
                for chunk in iter_chunks_fn(chunk_size=chunk_size):
                    if chunk:
                        yield chunk
                return

            read_fn = getattr(self._body, "read", None)
            if callable(read_fn):
                while True:
                    chunk = read_fn(chunk_size)
                    if not chunk:
                        break
                    yield chunk
                return

            raise StorageError("Unsupported stream body type.")
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        close_fn = getattr(self._body, "close", None)
        if callable(close_fn):
            close_fn()

    def __enter__(self) -> "StorageObjectStream":
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()


class StorageInterface(ABC):
    """Abstract storage backend for original and processed image objects."""

    @abstractmethod
    def save_bytes(
        self,
        storage_key: str,
        data: bytes,
        *,
        content_type: str | None = None,
    ) -> str:
        """Persist raw bytes at the given logical storage key."""

    @abstractmethod
    def save_fileobj(
        self,
        storage_key: str,
        fileobj: BinaryIO,
        *,
        content_type: str | None = None,
    ) -> str:
        """Persist a binary stream at the given logical storage key."""

    @abstractmethod
    def read_bytes(self, storage_key: str) -> bytes:
        """Read full object bytes for the given logical storage key."""

    @abstractmethod
    def open_stream(
        self,
        storage_key: str,
        *,
        chunk_size: int = 65536,
    ) -> StorageObjectStream:
        """Open a stream for reading an object without buffering it all in memory."""

    @abstractmethod
    def delete_object(self, storage_key: str) -> bool:
        """Delete an object idempotently. Returns False if known absent, True otherwise."""

    @abstractmethod
    def exists(self, storage_key: str) -> bool:
        """Check whether an object exists at the given logical storage key."""

    @abstractmethod
    def delete_prefix(self, prefix_key: str) -> bool:
        """Delete all objects under a logical prefix key."""

    @abstractmethod
    def check_readiness(self) -> None:
        """Perform a lightweight, non-destructive storage readiness check."""

    @abstractmethod
    def list_objects(self, prefix_key: str = "") -> Iterator[tuple[str, datetime]]:
        """Yield (logical_storage_key, last_modified_utc) without reading object bytes."""
