"""Database-reference-aware orphaned storage object reconciliation (FE-27 / FE-28)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.image import Image as ImageRecord
from app.models.job_dispatch_outbox import JobDispatchOutbox
from app.models.processing_job import ProcessingJob
from app.services.image_storage_service import get_storage
from app.services.storage_coordination import try_acquire_storage_key_lock
from app.services.storage_interface import StorageError

logger = logging.getLogger(__name__)

_ORPHAN_CLEANUP_ADVISORY_LOCK_ID = 882701


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _extract_job_id_from_key(storage_key: str) -> UUID | None:
    parts = storage_key.split("/")
    candidate: str | None = None
    if len(parts) >= 2 and parts[0] == "guests":
        candidate = parts[1]
    elif len(parts) >= 3 and parts[0] == "jobs":
        candidate = parts[2]
    if candidate is None:
        return None
    try:
        return UUID(candidate)
    except ValueError:
        return None


def _is_key_protected_live(db: Session, key: str, extracted_job_id: UUID | None) -> bool:
    """Re-verify against fresh DB state right before deletion (TOCTOU guard)."""
    db.expire_all()
    if db.scalar(
        select(ProcessingJob.id).where(
            or_(
                ProcessingJob.input_storage_key == key,
                ProcessingJob.processed_storage_key == key,
            )
        )
    ) is not None:
        return True
    if db.scalar(
        select(ImageRecord.id).where(
            or_(
                ImageRecord.original_storage_key == key,
                ImageRecord.processed_storage_key == key,
            )
        )
    ) is not None:
        return True
    if extracted_job_id is not None:
        if db.scalar(
            select(ProcessingJob.id).where(
                ProcessingJob.id == extracted_job_id,
                ProcessingJob.status.in_(("pending", "queued", "processing")),
            )
        ) is not None:
            return True
        if db.scalar(
            select(JobDispatchOutbox.id).where(
                JobDispatchOutbox.job_id == extracted_job_id,
                JobDispatchOutbox.status.in_(("pending", "dispatching")),
            )
        ) is not None:
            return True
    return False


def cleanup_orphaned_storage_objects(
    db: Session,
    *,
    grace_seconds: int | None = None,
    batch_size: int | None = None,
    dry_run: bool | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """
    Safely reconcile and optionally remove orphaned storage objects.

    Defaults to dry-run (ORPHAN_STORAGE_CLEANUP_ENABLED=False). Uses a PostgreSQL
    advisory lock for mutual exclusion across concurrent cleanup workers and
    performs a fresh DB re-check immediately before any deletion.
    """
    effective_grace = (
        grace_seconds
        if grace_seconds is not None
        else settings.ORPHAN_STORAGE_CLEANUP_GRACE_SECONDS
    )
    effective_batch = (
        batch_size if batch_size is not None else settings.ORPHAN_STORAGE_CLEANUP_BATCH_SIZE
    )
    effective_dry_run = (
        dry_run if dry_run is not None else (not settings.ORPHAN_STORAGE_CLEANUP_ENABLED)
    )

    is_postgres = getattr(getattr(db.bind, "dialect", None), "name", "") == "postgresql"
    acquired_lock = False
    if is_postgres:
        acquired_lock = bool(
            db.execute(
                text("SELECT pg_try_advisory_lock(:lock_id)"),
                {"lock_id": _ORPHAN_CLEANUP_ADVISORY_LOCK_ID},
            ).scalar()
        )
        if not acquired_lock:
            return {
                "examined": 0,
                "skipped_grace": 0,
                "skipped_referenced": 0,
                "skipped_active": 0,
                "skipped_locked": 1,
                "deleted": 0,
                "would_delete": 0,
                "errors": 0,
            }

    try:
        current = _utc_now(now)
        cutoff = current - timedelta(seconds=max(0, effective_grace))
        storage = get_storage()

        referenced_keys: set[str] = set()
        active_job_ids: set[UUID] = set()

        for job_id, status, in_key, out_key in db.execute(
            select(
                ProcessingJob.id,
                ProcessingJob.status,
                ProcessingJob.input_storage_key,
                ProcessingJob.processed_storage_key,
            )
        ):
            if in_key:
                referenced_keys.add(in_key)
            if out_key:
                referenced_keys.add(out_key)
            if status in ("pending", "queued", "processing"):
                active_job_ids.add(job_id)

        for orig_key, proc_key in db.execute(
            select(ImageRecord.original_storage_key, ImageRecord.processed_storage_key)
        ):
            if orig_key:
                referenced_keys.add(orig_key)
            if proc_key:
                referenced_keys.add(proc_key)

        examined = 0
        skipped_grace = 0
        skipped_referenced = 0
        skipped_active = 0
        deleted = 0
        would_delete = 0
        errors = 0

        for key, last_modified in storage.list_objects():
            if effective_batch > 0 and (deleted + would_delete) >= effective_batch:
                break
            examined += 1
            if _utc_now(last_modified) > cutoff:
                skipped_grace += 1
                continue
            if key in referenced_keys:
                skipped_referenced += 1
                continue
            extracted_job_id = _extract_job_id_from_key(key)
            if extracted_job_id is not None and extracted_job_id in active_job_ids:
                skipped_active += 1
                continue

            if effective_dry_run:
                would_delete += 1
                continue

            # Per-object advisory lock + TOCTOU guard: re-verify live DB while holding lock
            if not try_acquire_storage_key_lock(db, key):
                skipped_active += 1
                continue

            if _is_key_protected_live(db, key, extracted_job_id):
                db.commit()
                skipped_referenced += 1
                continue

            try:
                if storage.delete_object(key):
                    deleted += 1
                db.commit()
            except (OSError, StorageError) as exc:
                db.rollback()
                errors += 1
                logger.warning(
                    "Failed to delete orphaned storage object: %s",
                    type(exc).__name__,
                    extra={"event": "orphan_storage_delete_failed"},
                )

        return {
            "examined": examined,
            "skipped_grace": skipped_grace,
            "skipped_referenced": skipped_referenced,
            "skipped_active": skipped_active,
            "skipped_locked": 0,
            "deleted": deleted,
            "would_delete": would_delete,
            "errors": errors,
        }
    finally:
        if is_postgres and acquired_lock:
            db.execute(
                text("SELECT pg_advisory_unlock(:lock_id)"),
                {"lock_id": _ORPHAN_CLEANUP_ADVISORY_LOCK_ID},
            )
