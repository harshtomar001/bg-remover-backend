import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.processing_job import ProcessingJob
from app.services.image_storage_service import StorageError, delete_image, save_image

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
        input_key = f"jobs/{user_id}/{job_id}/original{extension}"
        raw_token = None
        token_hash = None
        expires_at = None
    else:
        input_key = f"guests/{job_id}/original{extension}"
        raw_token = secrets.token_urlsafe(32)
        token_hash = hash_job_token(raw_token)
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=settings.GUEST_JOB_EXPIRE_MINUTES)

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
    return job, raw_token


def mark_job_queued(db: Session, job: ProcessingJob, task_id: str) -> ProcessingJob:
    job.status = "queued"
    job.celery_task_id = task_id
    db.commit()
    db.refresh(job)
    logger.info(
        "Job queued",
        extra={"job_id": str(job.id), "task_id": task_id, "model_name": job.model_name},
    )
    return job


def cleanup_failed_submission(db: Session, job: ProcessingJob) -> None:
    """
    Compensate when queue submission fails so no orphaned pending job or staged
    input file remains.
    """
    input_key = job.input_storage_key
    try:
        db.delete(job)
        db.commit()
    except Exception:
        db.rollback()
        try:
            job.status = "failed"
            job.error_message = "Queue submission failed."
            db.commit()
        except Exception:
            db.rollback()
    try:
        delete_image(input_key)
    except (OSError, StorageError) as exc:
        logger.warning(
            "Failed to clean up staged input image after queue failure: %s",
            type(exc).__name__,
        )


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
