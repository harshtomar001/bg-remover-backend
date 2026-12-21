import logging
import threading
import time
from datetime import datetime, timezone
from io import BytesIO
from uuid import UUID

from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import beat_init, worker_process_init, worker_process_shutdown, worker_ready
from PIL import Image, UnidentifiedImageError
from sqlalchemy import select

from app.core.config import settings
from app.core.device import DeviceConfigurationError, get_device_diagnostics
from app.core.logging import clear_context, configure_logging, set_job_context
from app.core.metrics import (
    JOB_CLAIM_CONFLICTS_TOTAL,
    JOB_PROCESSING_DURATION_SECONDS,
    JOB_QUEUE_WAIT_SECONDS,
    JOB_TOTAL_DURATION_SECONDS,
    JOBS_COMPLETED_TOTAL,
    JOBS_RECONCILED_TOTAL,
    JOBS_RETRIED_TOTAL,
    RECONCILIATION_DURATION_SECONDS,
    RECONCILIATION_RUNS_TOTAL,
    WORKER_HEARTBEAT_TIMESTAMP,
    WORKER_PROCESSING_CURRENT,
    WORKER_UP,
    start_worker_metrics_server,
    stop_worker_metrics_server,
)
from app.db.database import SessionLocal, engine
from app.models.image import Image as ImageModel
from app.models.processing_job import ProcessingJob
from app.services.image_service import save_completed_image
from app.services.image_storage_service import StorageError, delete_image, read_image, save_image
from app.services.job_service import (
    SAFE_JOB_FAILURE_MESSAGE,
    claim_queued_job_for_processing,
    cleanup_expired_guest_jobs,
    complete_claimed_job,
    fail_claimed_job,
    reconcile_stale_queued_jobs,
    recover_stale_processing_jobs,
    requeue_claimed_job_for_retry,
)
from app.services.maintenance_gate import (
    capture_maintenance_gate_token,
    clear_maintenance_work_if_idle,
    mark_maintenance_work_pending,
    should_run_maintenance_db_check,
)
from app.services.outbox_service import dispatch_pending_outbox_events
from app.services.storage_coordination import acquire_storage_key_locks
from app.services.model_registry import model_manager
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)

_model_lock = threading.Lock()
_loaded_models: set[str] = set()


class PermanentJobError(Exception):
    """Error indicating the job input or configuration is permanently invalid."""


def get_or_load_model(model_name: str):
    """
    Thread-safe, per-worker-process model loader.
    Loads the requested model once per worker process and reuses it across jobs.
    When switching to a different model, releases previously loaded models to
    avoid holding multiple multi-gigabyte models in RAM or VRAM.
    """
    model = model_manager.get_model(model_name)
    if model_name in _loaded_models:
        return model

    with _model_lock:
        if model_name not in _loaded_models:
            for other_model_name in list(_loaded_models):
                if other_model_name != model_name:
                    logger.info(
                        "Unloading previous AI model before switching",
                        extra={"unloaded_model": other_model_name, "next_model": model_name},
                    )
                    try:
                        model_manager.get_model(other_model_name).unload_model()
                    except Exception:
                        logger.warning(
                            "Failed to cleanly unload model %s",
                            other_model_name,
                        )
                    _loaded_models.discard(other_model_name)

            diagnostics = get_device_diagnostics()
            logger.info(
                "Loading AI model in worker",
                extra={"model_name": model_name, **diagnostics},
            )
            model.load_model()
            _loaded_models.add(model_name)
            logger.info(
                "Worker model loaded",
                extra={"model_name": model_name, **diagnostics},
            )
    return model


@worker_process_init.connect
def _preload_default_model_on_process_init(**_kwargs) -> None:
    configure_logging(service_name="bgremove-worker")
    # Dispose any inherited parent connection pool after Celery prefork.
    engine.dispose()
    start_worker_metrics_server()
    if not settings.WORKER_PRELOAD_MODEL:
        return
    try:
        get_or_load_model(settings.DEFAULT_REMOVAL_MODEL)
    except Exception:
        logger.exception(
            "Failed to preload default AI model during worker_process_init",
            extra={"model_name": settings.DEFAULT_REMOVAL_MODEL},
        )


@worker_process_shutdown.connect
def _shutdown_worker_metrics_on_process_exit(**_kwargs) -> None:
    stop_worker_metrics_server()


@worker_ready.connect
def _log_worker_ready(**_kwargs) -> None:
    # Ensure any jobs stranded before worker startup/restart are verified once.
    try:
        mark_maintenance_work_pending()
    except Exception as exc:
        logger.warning(
            "Worker ready gate signalling skipped: %s",
            type(exc).__name__,
            extra={"event": "worker_ready_gate_warning"},
        )
    if not settings.WORKER_PRELOAD_MODEL:
        logger.info("Celery worker ready (model preload disabled)")
        return
    try:
        get_or_load_model(settings.DEFAULT_REMOVAL_MODEL)
        logger.info("Celery worker ready", extra={"model_name": settings.DEFAULT_REMOVAL_MODEL})
    except Exception:
        logger.exception(
            "Worker ready hook failed while ensuring model is loaded",
            extra={"model_name": settings.DEFAULT_REMOVAL_MODEL},
        )


@beat_init.connect
def _mark_gate_on_beat_init(**_kwargs) -> None:
    # Ensure any jobs stranded before Beat/Redis startup/restart are verified once.
    try:
        mark_maintenance_work_pending()
    except Exception as exc:
        logger.warning(
            "Beat init gate signalling skipped: %s",
            type(exc).__name__,
            extra={"event": "beat_init_gate_warning"},
        )


def _mark_job_failed(db, job: ProcessingJob, message: str = SAFE_JOB_FAILURE_MESSAGE) -> None:
    job.status = "failed"
    job.error_message = message
    job.completed_at = datetime.now(timezone.utc)
    db.commit()


def _extract_request_id(task, fallback_task_id: str) -> str:
    req = getattr(task, "request", None)
    headers = getattr(req, "headers", None) if req is not None else None
    if isinstance(headers, dict):
        req_id = headers.get("request_id")
        if isinstance(req_id, str) and req_id.strip():
            return req_id.strip()
    return f"task-{fallback_task_id}"


def _utc_dt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


@celery_app.task(
    bind=True,
    name="app.worker.tasks.process_background_removal",
    max_retries=2,
)
def process_background_removal(self, job_id: str) -> dict[str, str]:
    """Execute background-removal inference for a durable ProcessingJob."""
    celery_task_id = str(getattr(getattr(self, "request", None), "id", None) or job_id)
    correlation_id = _extract_request_id(self, celery_task_id)
    set_job_context(request_id=correlation_id, job_id=job_id, task_id=celery_task_id)
    db = SessionLocal()
    try:
        try:
            job_uuid = UUID(job_id)
        except ValueError:
            logger.warning(
                "Invalid job_id received by worker",
                extra={"event": "job_invalid_id", "job_id": job_id},
            )
            return {"status": "invalid_job_id"}

        claimed_attempt = claim_queued_job_for_processing(db, job_uuid)
        if claimed_attempt is None:
            existing = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_uuid))
            if existing is None:
                logger.warning(
                    "Job not found in database",
                    extra={"event": "job_not_found", "job_id": job_id},
                )
                return {"status": "not_found"}

            JOB_CLAIM_CONFLICTS_TOTAL.inc()
            logger.info(
                "Skipping job claim because state is %s",
                existing.status,
                extra={
                    "event": "job_claim_skipped",
                    "job_id": job_id,
                    "current_status": existing.status,
                },
            )
            if existing.status == "completed":
                return {"status": "completed", "job_id": job_id}
            return {"status": "skipped", "job_id": job_id}

        job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_uuid))
        if job is None:
            return {"status": "not_found"}

        started_at = _utc_dt(job.started_at) or datetime.now(timezone.utc)

        created_utc = _utc_dt(job.created_at)
        queue_wait_s = (
            max(0.0, (started_at - created_utc).total_seconds())
            if created_utc is not None
            else 0.0
        )
        JOB_QUEUE_WAIT_SECONDS.labels(model_name=job.model_name).observe(queue_wait_s)

        logger.info(
            "Job started",
            extra={
                "event": "job_started",
                "job_id": job_id,
                "model_name": job.model_name,
                "attempt": job.attempts,
                "queue_wait_ms": round(queue_wait_s * 1000, 2),
            },
        )

        original_image = None
        result_image = None
        output_buffer = None
        processing_start = time.monotonic()
        WORKER_UP.set(1.0)
        WORKER_HEARTBEAT_TIMESTAMP.set(time.time())
        WORKER_PROCESSING_CURRENT.inc()

        try:
            original_bytes = read_image(job.input_storage_key)

            with Image.open(BytesIO(original_bytes)) as img:
                original_image = img.copy()

            model = get_or_load_model(job.model_name)
            result_image = model.remove_background(original_image)

            output_buffer = BytesIO()
            result_image.save(output_buffer, format="PNG")
            output_bytes = output_buffer.getvalue()

            if job.user_id is not None:
                image_id = job.image_id
                processed_key = job.processed_storage_key
                created_image_keys: tuple[str, str] | None = None
                if image_id is None:
                    saved_image = save_completed_image(
                        db,
                        job.user_id,
                        job.original_filename,
                        original_bytes,
                        output_bytes,
                        job.content_type,
                        job.model_name,
                        image_id=job.id,
                        commit=False,
                    )
                    image_id = saved_image.id
                    processed_key = saved_image.processed_storage_key
                    created_image_keys = (
                        saved_image.original_storage_key,
                        saved_image.processed_storage_key,
                    )
                completed_ok = complete_claimed_job(
                    db,
                    job_id=job_uuid,
                    claimed_attempt=claimed_attempt,
                    processed_storage_key=processed_key or "",
                    image_id=image_id,
                    commit=False,
                )
                if not completed_ok:
                    db.rollback()
                    if created_image_keys is not None and db.get(ImageModel, image_id) is None:
                        for key in created_image_keys:
                            try:
                                delete_image(key)
                            except (OSError, StorageError) as exc:
                                logger.warning(
                                    "Failed to clean up stale-attempt image object: %s",
                                    type(exc).__name__,
                                    extra={"event": "stale_image_cleanup_failed", "job_id": job_id},
                                )
                    JOB_CLAIM_CONFLICTS_TOTAL.inc()
                    logger.warning(
                        "Stale worker attempt ignored on completion",
                        extra={
                            "event": "job_stale_completion_ignored",
                            "job_id": job_id,
                            "attempt": claimed_attempt,
                        },
                    )
                    return {"status": "stale_attempt_ignored", "job_id": job_id}
                try:
                    db.commit()
                except Exception:
                    db.rollback()
                    if created_image_keys is not None and db.get(ImageModel, image_id) is None:
                        for key in created_image_keys:
                            try:
                                delete_image(key)
                            except (OSError, StorageError):
                                pass
                    raise
                try:
                    delete_image(job.input_storage_key)
                except (OSError, StorageError) as exc:
                    logger.warning(
                        "Failed to delete staged input after job completion: %s",
                        type(exc).__name__,
                        extra={"event": "job_input_cleanup_failed", "job_id": job_id},
                    )
            else:
                processed_key = f"guests/{job.id}/processed.png"
                acquire_storage_key_locks(db, [processed_key])
                save_image(processed_key, output_bytes, content_type="image/png")
                completed_ok = complete_claimed_job(
                    db,
                    job_id=job_uuid,
                    claimed_attempt=claimed_attempt,
                    processed_storage_key=processed_key,
                    image_id=None,
                )
                if not completed_ok:
                    JOB_CLAIM_CONFLICTS_TOTAL.inc()
                    logger.warning(
                        "Stale worker attempt ignored on guest completion",
                        extra={
                            "event": "job_stale_completion_ignored",
                            "job_id": job_id,
                            "attempt": claimed_attempt,
                        },
                    )
                    return {"status": "stale_attempt_ignored", "job_id": job_id}

            completed_at = datetime.now(timezone.utc)

            processing_s = max(0.0, time.monotonic() - processing_start)
            total_s = (
                max(0.0, (completed_at - created_utc).total_seconds())
                if created_utc is not None
                else processing_s
            )
            JOB_PROCESSING_DURATION_SECONDS.labels(model_name=job.model_name).observe(processing_s)
            JOB_TOTAL_DURATION_SECONDS.labels(model_name=job.model_name).observe(total_s)
            JOBS_COMPLETED_TOTAL.labels(model_name=job.model_name, outcome="completed").inc()

            logger.info(
                "Job completed",
                extra={
                    "event": "job_completed",
                    "job_id": job_id,
                    "model_name": job.model_name,
                    "attempt": job.attempts,
                    "duration_ms": round(processing_s * 1000, 2),
                    "total_duration_ms": round(total_s * 1000, 2),
                },
            )
            return {"status": "completed", "job_id": job_id}

        except (
            FileNotFoundError,
            UnidentifiedImageError,
            ValueError,
            KeyError,
            PermanentJobError,
            DeviceConfigurationError,
        ) as exc:
            db.rollback()
            processing_s = max(0.0, time.monotonic() - processing_start)
            JOBS_COMPLETED_TOTAL.labels(model_name=job.model_name, outcome="failed").inc()
            logger.error(
                "Job failed permanently: %s",
                type(exc).__name__,
                extra={
                    "event": "job_failed_permanent",
                    "job_id": job_id,
                    "model_name": job.model_name,
                    "attempt": job.attempts,
                    "failure_category": type(exc).__name__,
                    "duration_ms": round(processing_s * 1000, 2),
                },
            )
            fail_claimed_job(
                db,
                job_id=job_uuid,
                claimed_attempt=claimed_attempt,
                message=SAFE_JOB_FAILURE_MESSAGE,
            )
            return {"status": "failed", "job_id": job_id}

        except (SoftTimeLimitExceeded, Exception) as exc:
            db.rollback()
            processing_s = max(0.0, time.monotonic() - processing_start)
            retries = getattr(self.request, "retries", 0)
            max_retries = getattr(self, "max_retries", 2)
            if retries < max_retries and not isinstance(exc, SoftTimeLimitExceeded):
                countdown = min(30, 5 * (retries + 1))
                requeued = requeue_claimed_job_for_retry(
                    db,
                    job_id=job_uuid,
                    claimed_attempt=claimed_attempt,
                    countdown_seconds=countdown,
                )
                if not requeued:
                    JOB_CLAIM_CONFLICTS_TOTAL.inc()
                    logger.warning(
                        "Stale worker attempt ignored on retry",
                        extra={
                            "event": "job_stale_retry_ignored",
                            "job_id": job_id,
                            "attempt": claimed_attempt,
                        },
                    )
                    return {"status": "stale_attempt_ignored", "job_id": job_id}

                JOBS_RETRIED_TOTAL.labels(model_name=job.model_name).inc()
                logger.warning(
                    "Job transient failure; scheduling retry (%s/%s): %s",
                    retries + 1,
                    max_retries,
                    type(exc).__name__,
                    extra={
                        "event": "job_retried",
                        "job_id": job_id,
                        "model_name": job.model_name,
                        "attempt": claimed_attempt,
                        "failure_category": type(exc).__name__,
                        "duration_ms": round(processing_s * 1000, 2),
                    },
                )
                raise self.retry(exc=exc, countdown=countdown)

            JOBS_COMPLETED_TOTAL.labels(model_name=job.model_name, outcome="failed").inc()
            logger.exception(
                "Job failed after exhausting retries",
                extra={
                    "event": "job_failed_exhausted",
                    "job_id": job_id,
                    "model_name": job.model_name,
                    "attempt": claimed_attempt,
                    "failure_category": type(exc).__name__,
                    "duration_ms": round(processing_s * 1000, 2),
                },
            )
            fail_claimed_job(
                db,
                job_id=job_uuid,
                claimed_attempt=claimed_attempt,
                message=SAFE_JOB_FAILURE_MESSAGE,
            )
            return {"status": "failed", "job_id": job_id}

        finally:
            WORKER_PROCESSING_CURRENT.dec()
            WORKER_HEARTBEAT_TIMESTAMP.set(time.time())
            if output_buffer is not None:
                output_buffer.close()
            if result_image is not None:
                result_image.close()
            if original_image is not None:
                original_image.close()

    finally:
        clear_context()
        db.close()


@celery_app.task(bind=True, name="app.worker.tasks.recover_stale_jobs_task")
def recover_stale_jobs_task(self) -> dict[str, int]:
    """Periodic maintenance task to fail jobs stuck in 'processing'."""
    if not should_run_maintenance_db_check():
        return {"recovered": 0, "skipped_idle": 1}

    gate_token = capture_maintenance_gate_token()
    celery_task_id = str(getattr(getattr(self, "request", None), "id", None) or "beat-recover")
    set_job_context(request_id=f"beat-{celery_task_id}", task_id=celery_task_id)
    db = SessionLocal()
    try:
        recovered = recover_stale_processing_jobs(db)
        clear_maintenance_work_if_idle(db, expected_token=gate_token)
        logger.info(
            "Stale job recovery completed",
            extra={"event": "stale_jobs_recovered", "recovered_count": recovered},
        )
        return {"recovered": recovered}
    except Exception:
        db.rollback()
        logger.exception("Stale job recovery task failed", extra={"event": "stale_jobs_recovery_failed"})
        raise
    finally:
        clear_context()
        db.close()


@celery_app.task(bind=True, name="app.worker.tasks.reconcile_stale_queued_jobs_task")
def reconcile_stale_queued_jobs_task(self) -> dict[str, int]:
    """Periodic maintenance task to republish stranded queued jobs."""
    if not should_run_maintenance_db_check():
        return {"examined": 0, "eligible": 0, "republished": 0, "publish_failed": 0, "skipped": 0, "skipped_idle": 1}

    gate_token = capture_maintenance_gate_token()
    celery_task_id = str(getattr(getattr(self, "request", None), "id", None) or "beat-reconcile")
    set_job_context(request_id=f"beat-{celery_task_id}", task_id=celery_task_id)
    started = time.monotonic()
    db = SessionLocal()
    try:
        outbox_summary = dispatch_pending_outbox_events(
            db,
            publish_fn=lambda job, req_id: process_background_removal.apply_async(
                args=[str(job.id)],
                task_id=str(job.id),
                headers={"request_id": req_id or f"outbox-{celery_task_id}"},
            ),
        )
        summary = reconcile_stale_queued_jobs(
            db,
            publish_fn=lambda job: process_background_removal.apply_async(
                args=[str(job.id)],
                task_id=str(job.id),
                headers={"request_id": f"reconcile-{celery_task_id}"},
            ),
        )
        summary["outbox_dispatched"] = outbox_summary["dispatched"]
        summary["outbox_failed"] = outbox_summary["failed"]
        clear_maintenance_work_if_idle(db, expected_token=gate_token)
        duration_s = max(0.0, time.monotonic() - started)
        RECONCILIATION_DURATION_SECONDS.observe(duration_s)
        RECONCILIATION_RUNS_TOTAL.labels(outcome="success").inc()
        if summary["republished"]:
            JOBS_RECONCILED_TOTAL.labels(outcome="republished").inc(summary["republished"])
        if summary["publish_failed"]:
            JOBS_RECONCILED_TOTAL.labels(outcome="publish_failed").inc(summary["publish_failed"])
        if summary["skipped"]:
            JOBS_RECONCILED_TOTAL.labels(outcome="skipped").inc(summary["skipped"])
        logger.info(
            "Queued job reconciliation completed",
            extra={
                "event": "queued_jobs_reconciled",
                **summary,
                "duration_ms": round(duration_s * 1000, 2),
            },
        )
        return summary
    except Exception:
        db.rollback()
        RECONCILIATION_RUNS_TOTAL.labels(outcome="error").inc()
        logger.exception(
            "Queued job reconciliation task failed",
            extra={"event": "queued_jobs_reconciliation_failed"},
        )
        raise
    finally:
        clear_context()
        db.close()


@celery_app.task(bind=True, name="app.worker.tasks.cleanup_expired_guest_jobs_task")
def cleanup_expired_guest_jobs_task(self) -> dict[str, int]:
    """Periodic maintenance task to delete expired guest jobs and files."""
    if not should_run_maintenance_db_check():
        return {"cleaned": 0, "skipped_idle": 1}

    gate_token = capture_maintenance_gate_token()
    celery_task_id = str(getattr(getattr(self, "request", None), "id", None) or "beat-cleanup")
    set_job_context(request_id=f"beat-{celery_task_id}", task_id=celery_task_id)
    db = SessionLocal()
    try:
        cleaned = cleanup_expired_guest_jobs(db)
        clear_maintenance_work_if_idle(db, expected_token=gate_token)
        logger.info(
            "Expired guest job cleanup completed",
            extra={"event": "expired_guest_jobs_cleaned", "cleaned_count": cleaned},
        )
        return {"cleaned": cleaned}
    except Exception:
        db.rollback()
        logger.exception("Expired guest job cleanup task failed", extra={"event": "expired_guest_cleanup_failed"})
        raise
    finally:
        clear_context()
        db.close()


@celery_app.task(bind=True, name="app.worker.tasks.deliver_password_reset_email_task", max_retries=3)
def deliver_password_reset_email_task(self, token_id: str, email: str, otp: str) -> dict[str, str]:
    """Deliver a password-reset OTP email via Celery with bounded retries and token cleanup."""
    from datetime import datetime, timezone
    from uuid import UUID
    from app.models.password_reset_token import PasswordResetToken
    from app.services.password_reset_service import (
        PasswordResetEmailDeliveryError,
        send_password_reset_email,
    )

    try:
        send_password_reset_email(email, otp)
        return {"status": "sent"}
    except PasswordResetEmailDeliveryError as exc:
        retries = int(getattr(getattr(self, "request", None), "retries", 0) or 0)
        max_retries = int(getattr(self, "max_retries", 3) or 3)
        if retries < max_retries:
            countdown = min(30, 5 * (2**retries))
            raise self.retry(exc=exc, countdown=countdown)

        db = SessionLocal()
        try:
            token = db.get(PasswordResetToken, UUID(token_id))
            if token is not None and token.consumed_at is None:
                token.consumed_at = datetime.now(timezone.utc)
                db.commit()
        finally:
            db.close()
        logger.warning(
            "Password reset email delivery failed after retries",
            extra={"event": "password_reset_email_failed"},
        )
        return {"status": "failed"}
