"""Transactional outbox dispatch and crash-recovery relay service (FE-23)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.metrics import OUTBOX_DISPATCH_ATTEMPTS_TOTAL, OUTBOX_RECOVERED_TOTAL
from app.models.job_dispatch_outbox import JobDispatchOutbox
from app.models.processing_job import ProcessingJob
from app.services.maintenance_gate import mark_maintenance_work_pending

logger = logging.getLogger(__name__)


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _compute_backoff_seconds(attempts: int) -> int:
    base = max(1, int(settings.OUTBOX_BACKOFF_BASE_SECONDS))
    cap = max(base, int(settings.OUTBOX_BACKOFF_MAX_SECONDS))
    exponent = max(0, attempts - 1)
    return min(base * (2**exponent), cap)


def _mark_outbox_delivered(
    db: Session,
    outbox_id: UUID,
    job_id: UUID,
    current: datetime,
    task_id: str | None = None,
) -> None:
    db.execute(
        update(JobDispatchOutbox)
        .where(
            JobDispatchOutbox.id == outbox_id,
            JobDispatchOutbox.status != "delivered",
        )
        .values(
            status="delivered",
            delivered_at=current,
            last_error=None,
            updated_at=current,
        )
        .execution_options(synchronize_session=False)
    )
    db.execute(
        update(ProcessingJob)
        .where(
            ProcessingJob.id == job_id,
            ProcessingJob.status == "pending",
        )
        .values(
            status="queued",
            celery_task_id=task_id or str(job_id),
            last_enqueued_at=current,
            updated_at=current,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    db.expire_all()


def _record_outbox_failure(
    db: Session,
    outbox_id: UUID,
    job_id: UUID,
    attempts: int,
    max_attempts: int,
    error_name: str,
    current: datetime,
) -> str:
    if attempts >= max_attempts:
        db.execute(
            update(JobDispatchOutbox)
            .where(
                JobDispatchOutbox.id == outbox_id,
                JobDispatchOutbox.status != "delivered",
            )
            .values(
                status="failed",
                last_error=error_name[:255],
                updated_at=current,
            )
            .execution_options(synchronize_session=False)
        )
        db.execute(
            update(ProcessingJob)
            .where(
                ProcessingJob.id == job_id,
                ProcessingJob.status == "pending",
            )
            .values(
                status="failed",
                error_message="Background processing could not be queued. Please try again.",
                completed_at=current,
                updated_at=current,
            )
            .execution_options(synchronize_session=False)
        )
        db.commit()
        return "failed"

    backoff_s = _compute_backoff_seconds(attempts)
    db.execute(
        update(JobDispatchOutbox)
        .where(
            JobDispatchOutbox.id == outbox_id,
            JobDispatchOutbox.status != "delivered",
        )
        .values(
            status="pending",
            next_attempt_at=current + timedelta(seconds=backoff_s),
            last_error=error_name[:255],
            updated_at=current,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    db.expire_all()
    return "retry"


def dispatch_outbox_event_for_job(
    db: Session,
    job_id: UUID,
    publish_fn: Callable[[ProcessingJob, str | None], Any],
    now: datetime | None = None,
) -> bool:
    """
    Claim and immediately dispatch the pending outbox event for a newly staged job.

    Raises on broker publication failure after recording the failure/retry state so
    synchronous API submission can preserve its existing HTTP 503 contract.
    """
    current = _utc_now(now)
    claim_res = db.execute(
        update(JobDispatchOutbox)
        .where(
            JobDispatchOutbox.job_id == job_id,
            JobDispatchOutbox.status == "pending",
        )
        .values(
            status="dispatching",
            attempts=JobDispatchOutbox.attempts + 1,
            claimed_at=current,
            updated_at=current,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if int(claim_res.rowcount or 0) != 1:
        return False

    outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job_id))
    job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
    if outbox is None or job is None:
        return False

    try:
        task = publish_fn(job, outbox.request_id)
        task_id = str(getattr(task, "id", None) or job.id)
        _mark_outbox_delivered(db, outbox.id, job.id, current, task_id=task_id)
        OUTBOX_DISPATCH_ATTEMPTS_TOTAL.labels(outcome="delivered").inc()
        mark_maintenance_work_pending()
        return True
    except Exception as exc:
        outcome = _record_outbox_failure(
            db,
            outbox.id,
            job.id,
            attempts=outbox.attempts,
            max_attempts=outbox.max_attempts,
            error_name=type(exc).__name__,
            current=current,
        )
        OUTBOX_DISPATCH_ATTEMPTS_TOTAL.labels(outcome=outcome).inc()
        mark_maintenance_work_pending()
        raise


def dispatch_pending_outbox_events(
    db: Session,
    publish_fn: Callable[[ProcessingJob, str | None], Any],
    batch_size: int | None = None,
    claim_timeout_seconds: int | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """
    Relay pending or timed-out dispatching outbox events safely across concurrent workers.
    """
    current = _utc_now(now)
    effective_batch = batch_size if batch_size is not None else settings.OUTBOX_DISPATCH_BATCH_SIZE
    effective_claim_timeout = (
        claim_timeout_seconds
        if claim_timeout_seconds is not None
        else settings.OUTBOX_CLAIM_TIMEOUT_SECONDS
    )
    stale_claim_cutoff = current - timedelta(seconds=effective_claim_timeout)

    candidates = db.scalars(
        select(JobDispatchOutbox)
        .where(
            or_(
                and_(
                    JobDispatchOutbox.status == "pending",
                    JobDispatchOutbox.next_attempt_at <= current,
                ),
                and_(
                    JobDispatchOutbox.status == "dispatching",
                    JobDispatchOutbox.claimed_at.is_not(None),
                    JobDispatchOutbox.claimed_at <= stale_claim_cutoff,
                ),
            )
        )
        .order_by(JobDispatchOutbox.created_at.asc())
        .limit(effective_batch)
    ).all()

    dispatched = 0
    retry_scheduled = 0
    failed = 0
    skipped = 0

    for candidate in candidates:
        expected_status = candidate.status
        claim_stmt = (
            update(JobDispatchOutbox)
            .where(
                JobDispatchOutbox.id == candidate.id,
                JobDispatchOutbox.status == expected_status,
            )
        )
        if expected_status == "pending":
            claim_stmt = claim_stmt.where(JobDispatchOutbox.next_attempt_at <= current)
        else:
            claim_stmt = claim_stmt.where(
                JobDispatchOutbox.claimed_at.is_not(None),
                JobDispatchOutbox.claimed_at <= stale_claim_cutoff,
            )

        claim_res = db.execute(
            claim_stmt.values(
                status="dispatching",
                attempts=JobDispatchOutbox.attempts + 1,
                claimed_at=current,
                updated_at=current,
            ).execution_options(synchronize_session=False)
        )
        db.commit()
        if int(claim_res.rowcount or 0) != 1:
            skipped += 1
            continue

        outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.id == candidate.id))
        if outbox is None:
            skipped += 1
            continue
        db.refresh(outbox)

        job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == outbox.job_id))
        if job is None:
            skipped += 1
            continue

        is_expired = job.expires_at is not None and _utc_now(job.expires_at) <= current
        if is_expired or job.status == "failed":
            db.execute(
                update(JobDispatchOutbox)
                .where(JobDispatchOutbox.id == outbox.id)
                .values(status="failed", last_error="JobExpiredOrFailed", updated_at=current)
                .execution_options(synchronize_session=False)
            )
            db.commit()
            skipped += 1
            continue

        if job.status in ("queued", "processing", "completed"):
            _mark_outbox_delivered(db, outbox.id, job.id, current, task_id=job.celery_task_id)
            skipped += 1
            continue

        try:
            task = publish_fn(job, outbox.request_id)
            task_id = str(getattr(task, "id", None) or job.id)
            _mark_outbox_delivered(db, outbox.id, job.id, current, task_id=task_id)
            dispatched += 1
            OUTBOX_DISPATCH_ATTEMPTS_TOTAL.labels(outcome="delivered").inc()
            OUTBOX_RECOVERED_TOTAL.inc()
            mark_maintenance_work_pending()
        except Exception as exc:
            outcome = _record_outbox_failure(
                db,
                outbox.id,
                job.id,
                attempts=outbox.attempts,
                max_attempts=outbox.max_attempts,
                error_name=type(exc).__name__,
                current=current,
            )
            OUTBOX_DISPATCH_ATTEMPTS_TOTAL.labels(outcome=outcome).inc()
            if outcome == "failed":
                failed += 1
            else:
                retry_scheduled += 1
            logger.warning(
                "Outbox relay dispatch failed for job %s (%s): %s",
                job.id,
                outcome,
                type(exc).__name__,
                extra={"event": "outbox_dispatch_failed", "job_id": str(job.id), "outcome": outcome},
            )

    return {
        "examined": len(candidates),
        "dispatched": dispatched,
        "retry_scheduled": retry_scheduled,
        "failed": failed,
        "skipped": skipped,
    }
