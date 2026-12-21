import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from app.services.storage_interface import (
    StorageError,
    StorageInterface,
    StorageObjectStream,
    validate_storage_key,
)


class LocalFilesystemStorage(StorageInterface):
    """Local filesystem storage adapter with atomic writes and path-traversal protection."""

    def __init__(self, root_dir: Path | Callable[[], Path]) -> None:
        self._root_dir = root_dir

    @property
    def root_dir(self) -> Path:
        root = self._root_dir() if callable(self._root_dir) else self._root_dir
        return Path(root).resolve()

    def resolve_path(self, storage_key: str) -> Path:
        normalized_key = validate_storage_key(storage_key)
        root = self.root_dir
        resolved_path = (root / normalized_key).resolve()

        try:
            resolved_path.relative_to(root)
        except ValueError as exc:
            raise ValueError("Invalid storage key: path traversal detected.") from exc

        return resolved_path

    def save_bytes(
        self,
        storage_key: str,
        data: bytes,
        *,
        content_type: str | None = None,
    ) -> str:
        if not isinstance(data, bytes) or not data:
            raise ValueError("Image data must be non-empty bytes.")

        destination = self.resolve_path(storage_key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None

        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=destination.parent,
                prefix=".upload_",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                temp_file.write(data)
                temp_file.flush()
                os.fsync(temp_file.fileno())

            os.replace(temp_path, destination)
            return validate_storage_key(storage_key)
        except Exception:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            raise

    def save_fileobj(
        self,
        storage_key: str,
        fileobj: BinaryIO,
        *,
        content_type: str | None = None,
    ) -> str:
        destination = self.resolve_path(storage_key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        total_written = 0

        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=destination.parent,
                prefix=".upload_",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                while True:
                    chunk = fileobj.read(65536)
                    if not chunk:
                        break
                    temp_file.write(chunk)
                    total_written += len(chunk)

                if total_written == 0:
                    raise ValueError("Image stream must not be empty.")

                temp_file.flush()
                os.fsync(temp_file.fileno())

            os.replace(temp_path, destination)
            return validate_storage_key(storage_key)
        except Exception:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            raise

    def read_bytes(self, storage_key: str) -> bytes:
        file_path = self.resolve_path(storage_key)
        if not file_path.is_file():
            raise FileNotFoundError(f"Image not found: {storage_key}")
        return file_path.read_bytes()

    def open_stream(
        self,
        storage_key: str,
        *,
        chunk_size: int = 65536,
    ) -> StorageObjectStream:
        file_path = self.resolve_path(storage_key)
        if not file_path.is_file():
            raise FileNotFoundError(f"Image not found: {storage_key}")

        file_size = file_path.stat().st_size
        handle = file_path.open("rb")
        return StorageObjectStream(handle, content_length=file_size)

    def delete_object(self, storage_key: str) -> bool:
        file_path = self.resolve_path(storage_key)
        if not file_path.is_file():
            return False
        file_path.unlink()
        return True

    def exists(self, storage_key: str) -> bool:
        file_path = self.resolve_path(storage_key)
        return file_path.is_file()

    def delete_prefix(self, prefix_key: str) -> bool:
        directory = self.resolve_path(prefix_key)
        if directory == self.root_dir:
            raise ValueError("Refusing to delete storage root directory.")
        if not directory.exists():
            return False
        if not directory.is_dir():
            raise ValueError("User storage path is not a directory.")
        shutil.rmtree(directory)
        return True

    def check_readiness(self) -> None:
        root = self.root_dir
        if not root.exists() or not root.is_dir():
            raise StorageError("Local storage directory does not exist.")
        if not os.access(root, os.R_OK | os.W_OK | os.X_OK):
            raise StorageError("Local storage directory is not accessible.")

    def list_objects(self, prefix_key: str = "") -> Iterator[tuple[str, datetime]]:
        root = self.root_dir
        base = self.resolve_path(prefix_key) if prefix_key else root
        if not base.exists():
            return
        if base.is_file():
            rel = base.relative_to(root).as_posix()
            mtime = datetime.fromtimestamp(base.stat().st_mtime, tz=timezone.utc)
            yield validate_storage_key(rel), mtime
            return
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            if path.name.startswith(".upload_") and path.name.endswith(".tmp"):
                continue
            rel = path.relative_to(root).as_posix()
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            yield validate_storage_key(rel), mtime
