"""Per-object PostgreSQL advisory lock coordination for storage writers and cleanup (FE-29)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.storage_interface import validate_storage_key


def storage_key_lock_id(storage_key: str) -> int:
    """
    Map a normalized logical storage key deterministically to a signed 63-bit
    positive integer for PostgreSQL pg_advisory_xact_lock / pg_try_advisory_xact_lock.
    """
    normalized = validate_storage_key(storage_key)
    digest = hashlib.blake2b(normalized.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") & 0x7FFFFFFFFFFFFFFF


def _is_postgresql(db: Session) -> bool:
    return getattr(getattr(db.bind, "dialect", None), "name", "") == "postgresql"


def acquire_storage_key_locks(db: Session, storage_keys: Iterable[str]) -> None:
    """
    Acquire transaction-scoped advisory locks for one or more storage keys in
    canonical sorted order to prevent deadlocks. Automatically released on
    commit, rollback, or connection close.
    """
    lock_ids = sorted({storage_key_lock_id(key) for key in storage_keys if key})
    if not lock_ids or not _is_postgresql(db):
        return
    for lock_id in lock_ids:
        db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})


def try_acquire_storage_key_lock(db: Session, storage_key: str) -> bool:
    """
    Non-blocking attempt to acquire a transaction-scoped advisory lock for a
    single storage key. Returns True on non-PostgreSQL backends or when acquired.
    """
    if not _is_postgresql(db):
        return True
    lock_id = storage_key_lock_id(storage_key)
    return bool(
        db.execute(
            text("SELECT pg_try_advisory_xact_lock(:lock_id)"),
            {"lock_id": lock_id},
        ).scalar()
    )
