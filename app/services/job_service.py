import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.job_dispatch_outbox import JobDispatchOutbox
from app.models.processing_job import ProcessingJob
from app.services.image_storage_service import StorageError, delete_image, save_image
from app.services.maintenance_gate import mark_maintenance_work_pending
from app.services.storage_coordination import acquire_storage_key_locks
from app.services.user_service import get_locked_active_user

logger = logging.getLogger(__name__)

SAFE_JOB_FAILURE_MESSAGE = "Background removal failed. Please try again."


def hash_job_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def verify_job_token(raw_token: str | None, stored_hash: str | None) -> bool:
    if not raw_token or not stored_hash:
        return False
    candidate_hash = hash_job_token(raw_token)
    return hmac.compare_digest(candidate_hash, stored_hash)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def is_job_expired(job: ProcessingJob, now: datetime | None = None) -> bool:
    if job.expires_at is None:
        return False
    current = now or datetime.now(timezone.utc)
    return _utc(job.expires_at) <= current


def stage_and_create_job(
    db: Session,
    *,
    user_id: UUID | None,
    original_filename: str,
    image_bytes: bytes,
    content_type: str,
    model_name: str,
    request_id: str | None = None,
) -> tuple[ProcessingJob, str | None]:
    """
    Stage the validated input image to storage and persist a pending job record.

    Returns (job, raw_guest_token). `raw_guest_token` is None for authenticated
    users and a one-time random capability token for guest submissions.
    """
    job_id = uuid.uuid4()
    extension = Path(original_filename).suffix.lower()
    if extension not in {".png", ".jpg", ".jpeg", ".webp"}:
        extension = ".png"

    if user_id is not None:
        get_locked_active_user(db, user_id)
        input_key = f"jobs/{user_id}/{job_id}/original{extension}"
        raw_token = None
        token_hash = None
        expires_at = None
    else:
        input_key = f"guests/{job_id}/original{extension}"
        raw_token = secrets.token_urlsafe(32)
        token_hash = hash_job_token(raw_token)
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=settings.GUEST_JOB_EXPIRE_MINUTES)

    acquire_storage_key_locks(db, [input_key])
    save_image(input_key, image_bytes, content_type=content_type)

    try:
        job = ProcessingJob(
            id=job_id,
            user_id=user_id,
            access_token_hash=token_hash,
            original_filename=original_filename,
            content_type=content_type,
            size_bytes=len(image_bytes),
            input_storage_key=input_key,
            model_name=model_name,
            status="pending",
            expires_at=expires_at,
        )
        db.add(job)
        db.flush()
        db.add(
            JobDispatchOutbox(
                job_id=job_id,
                status="pending",
                max_attempts=settings.OUTBOX_MAX_ATTEMPTS,
                request_id=request_id,
            )
        )
        db.commit()
        db.refresh(job)
    except Exception:
        db.rollback()
        try:
            delete_image(input_key)
        except (OSError, StorageError) as exc:
            logger.warning(
                "Failed to remove staged input image on DB rollback: %s",
                type(exc).__name__,
            )
        raise

    logger.info(
        "Job created",
        extra={"job_id": str(job.id), "model_name": model_name, "is_guest": user_id is None},
    )
    mark_maintenance_work_pending()
    return job, raw_token


def mark_job_queued(db: Session, job: ProcessingJob, task_id: str) -> ProcessingJob:
    now = datetime.now(timezone.utc)
    job.status = "queued"
    job.celery_task_id = task_id
    job.last_enqueued_at = now
    db.execute(
        update(JobDispatchOutbox)
        .where(
            JobDispatchOutbox.job_id == job.id,
            JobDispatchOutbox.status.in_(("pending", "dispatching")),
        )
        .values(
            status="delivered",
            delivered_at=now,
            last_error=None,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    db.refresh(job)
    mark_maintenance_work_pending()
    logger.info(
        "Job queued",
        extra={"job_id": str(job.id), "task_id": task_id, "model_name": job.model_name},
    )
    return job


def claim_queued_job_for_processing(
    db: Session,
    job_id: UUID,
    *,
    now: datetime | None = None,
) -> int | None:
    """
    Atomically claim a queued, unexpired job for execution.

    Returns the incremented attempt number when claimed, or None if the job
    is missing, expired, already processing, completed, or failed.
    """
    current = now or datetime.now(timezone.utc)
    stmt = (
        update(ProcessingJob)
        .where(
            ProcessingJob.id == job_id,
            ProcessingJob.status == "queued",
            or_(
                ProcessingJob.expires_at.is_(None),
                ProcessingJob.expires_at > current,
            ),
        )
        .values(
            status="processing",
            attempts=ProcessingJob.attempts + 1,
            started_at=current,
            updated_at=current,
        )
        .returning(ProcessingJob.attempts)
        .execution_options(synchronize_session=False)
    )
    claimed_attempt = db.execute(stmt).scalar_one_or_none()
    db.commit()
    return int(claimed_attempt) if claimed_attempt is not None else None


def complete_claimed_job(
    db: Session,
    *,
    job_id: UUID,
    claimed_attempt: int,
    processed_storage_key: str,
    image_id: UUID | None = None,
    now: datetime | None = None,
    commit: bool = True,
) -> bool:
    """
    Atomically mark a claimed job completed only if this attempt still owns it.
    Prevents stale workers from overwriting newer attempts or recovered failures.
    """
    current = now or datetime.now(timezone.utc)
    stmt = (
        update(ProcessingJob)
        .where(
            ProcessingJob.id == job_id,
            ProcessingJob.status == "processing",
            ProcessingJob.attempts == claimed_attempt,
        )
        .values(
            status="completed",
            error_message=None,
            completed_at=current,
            processed_storage_key=processed_storage_key,
            image_id=image_id,
            updated_at=current,
        )
        .execution_options(synchronize_session=False)
    )
    result = db.execute(stmt)
    if commit:
        db.commit()
    return int(result.rowcount or 0) == 1


def fail_claimed_job(
    db: Session,
    *,
    job_id: UUID,
    claimed_attempt: int,
    message: str = SAFE_JOB_FAILURE_MESSAGE,
    now: datetime | None = None,
) -> bool:
    """Atomically mark a claimed job failed only if this attempt still owns it."""
    current = now or datetime.now(timezone.utc)
    stmt = (
        update(ProcessingJob)
        .where(
            ProcessingJob.id == job_id,
            ProcessingJob.status == "processing",
            ProcessingJob.attempts == claimed_attempt,
        )
        .values(
            status="failed",
            error_message=message,
            completed_at=current,
            updated_at=current,
        )
        .execution_options(synchronize_session=False)
    )
    result = db.execute(stmt)
    db.commit()
    return int(result.rowcount or 0) == 1


def requeue_claimed_job_for_retry(
    db: Session,
    *,
    job_id: UUID,
    claimed_attempt: int,
    countdown_seconds: int = 0,
    now: datetime | None = None,
) -> bool:
    """Atomically return a claimed job to 'queued' for retry if this attempt still owns it."""
    current = now or datetime.now(timezone.utc)
    next_enqueue = current + timedelta(seconds=max(0, countdown_seconds))
    stmt = (
        update(ProcessingJob)
        .where(
            ProcessingJob.id == job_id,
            ProcessingJob.status == "processing",
            ProcessingJob.attempts == claimed_attempt,
        )
        .values(
            status="queued",
            last_enqueued_at=next_enqueue,
            updated_at=current,
        )
        .execution_options(synchronize_session=False)
    )
    result = db.execute(stmt)
    db.commit()
    ok = int(result.rowcount or 0) == 1
    if ok:
        mark_maintenance_work_pending()
    return ok


def cleanup_failed_submission(db: Session, job: ProcessingJob) -> None:
    """
    Compensate when queue submission fails so no orphaned pending job or staged
    input file remains.
    """
    input_key = job.input_storage_key
    acquire_storage_key_locks(db, [input_key])
    try:
        db.delete(job)
        db.flush()
        try:
            delete_image(input_key)
        except (OSError, StorageError) as exc:
            logger.warning(
                "Failed to clean up staged input image after queue failure: %s",
                type(exc).__name__,
            )
        db.commit()
    except Exception:
        db.rollback()
        try:
            job.status = "failed"
            job.error_message = "Queue submission failed."
            db.commit()
        except Exception:
            db.rollback()


def get_authorized_job(
    db: Session,
    *,
    job_id: UUID,
    user_id: UUID | None,
    guest_token: str | None,
) -> ProcessingJob | None:
    """
    Fetch a ProcessingJob only if the caller owns it (authenticated user_id) or
    presents a valid guest capability token. Returns None for unauthorized
    access so callers can return 404 without leaking existence.
    """
    job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
    if job is None:
        return None

    if job.user_id is not None:
        if user_id is None or job.user_id != user_id:
            return None
        return job

    if not verify_job_token(guest_token, job.access_token_hash):
        return None

    return job


def recover_stale_processing_jobs(db: Session, timeout_seconds: int | None = None) -> int:
    """
    Mark jobs stuck in 'processing' beyond STALE_JOB_TIMEOUT_SECONDS as 'failed'
    so clients do not poll indefinitely if a worker crashes mid-inference.
    """
    effective_timeout = timeout_seconds or settings.STALE_JOB_TIMEOUT_SECONDS
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=effective_timeout)
    result = db.execute(
        update(ProcessingJob)
        .where(
            ProcessingJob.status == "processing",
            ProcessingJob.started_at.is_not(None),
            ProcessingJob.started_at < cutoff,
        )
        .values(
            status="failed",
            error_message=SAFE_JOB_FAILURE_MESSAGE,
            completed_at=datetime.now(timezone.utc),
        )
    )
    db.commit()
    return int(result.rowcount or 0)


def reconcile_stale_queued_jobs(
    db: Session,
    *,
    publish_fn: Callable[[ProcessingJob], Any],
    grace_seconds: int | None = None,
    batch_size: int | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """
    Discover queued jobs that exceeded the dispatch grace interval (e.g. after
    Redis/Valkey broker message loss), atomically advance their dispatch lease
    timestamp, commit before network I/O, and republish them in bounded batches.
    """
    current = now or datetime.now(timezone.utc)
    effective_grace = (
        grace_seconds if grace_seconds is not None else settings.QUEUED_JOB_RECONCILE_GRACE_SECONDS
    )
    effective_batch = (
        batch_size if batch_size is not None else settings.QUEUED_JOB_RECONCILE_BATCH_SIZE
    )
    cutoff = current - timedelta(seconds=effective_grace)

    candidate_jobs = db.scalars(
        select(ProcessingJob)
        .where(
            ProcessingJob.status == "queued",
            or_(
                ProcessingJob.expires_at.is_(None),
                ProcessingJob.expires_at > current,
            ),
            or_(
                and_(
                    ProcessingJob.last_enqueued_at.is_not(None),
                    ProcessingJob.last_enqueued_at <= cutoff,
                ),
                and_(
                    ProcessingJob.last_enqueued_at.is_(None),
                    ProcessingJob.created_at <= cutoff,
                ),
            ),
        )
        .order_by(ProcessingJob.created_at.asc())
        .limit(effective_batch)
    ).all()

    republished = 0
    publish_failed = 0
    skipped = 0

    for job in candidate_jobs:
        claim_dispatch_stmt = (
            update(ProcessingJob)
            .where(
                ProcessingJob.id == job.id,
                ProcessingJob.status == "queued",
                or_(
                    ProcessingJob.expires_at.is_(None),
                    ProcessingJob.expires_at > current,
                ),
                or_(
                    and_(
                        ProcessingJob.last_enqueued_at.is_not(None),
                        ProcessingJob.last_enqueued_at <= cutoff,
                    ),
                    and_(
                        ProcessingJob.last_enqueued_at.is_(None),
                        ProcessingJob.created_at <= cutoff,
                    ),
                ),
            )
            .values(
                last_enqueued_at=current,
                updated_at=current,
            )
            .execution_options(synchronize_session=False)
        )
        res = db.execute(claim_dispatch_stmt)
        db.commit()
        if int(res.rowcount or 0) != 1:
            skipped += 1
            continue

        try:
            publish_fn(job)
            republished += 1
        except Exception as exc:
            publish_failed += 1
            logger.warning(
                "Failed to republish stale queued job %s: %s",
                job.id,
                type(exc).__name__,
                extra={"event": "queued_job_republish_failed", "job_id": str(job.id)},
            )

    return {
        "examined": len(candidate_jobs),
        "eligible": republished + publish_failed,
        "republished": republished,
        "publish_failed": publish_failed,
        "skipped": skipped,
    }


def cleanup_expired_guest_jobs(db: Session) -> int:
    """Delete expired guest job files and records."""
    now = datetime.now(timezone.utc)
    expired_jobs = db.scalars(
        select(ProcessingJob).where(
            ProcessingJob.user_id.is_(None),
            ProcessingJob.status != "processing",
            ProcessingJob.expires_at.is_not(None),
            ProcessingJob.expires_at <= now,
        )
    ).all()

    all_keys = [
        key
        for job in expired_jobs
        for key in (job.input_storage_key, job.processed_storage_key)
        if key
    ]
    acquire_storage_key_locks(db, all_keys)

    count = 0
    for job in expired_jobs:
        storage_cleanup_ok = True
        for key in (job.input_storage_key, job.processed_storage_key):
            if key:
                try:
                    delete_image(key)
                except (OSError, StorageError) as exc:
                    storage_cleanup_ok = False
                    logger.warning(
                        "Failed to remove expired guest file for job %s: %s",
                        job.id,
                        type(exc).__name__,
                    )
        if not storage_cleanup_ok:
            continue
        db.delete(job)
        count += 1

    if count:
        db.commit()
    return count
