import logging
import threading
from datetime import datetime, timezone
from io import BytesIO
from uuid import UUID

from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import worker_process_init, worker_ready
from PIL import Image, UnidentifiedImageError
from sqlalchemy import select

from app.core.config import settings
from app.core.device import DeviceConfigurationError, get_device_diagnostics
from app.db.database import SessionLocal
from app.models.processing_job import ProcessingJob
from app.services.image_service import save_completed_image
from app.services.image_storage_service import StorageError, delete_image, read_image, save_image
from app.services.job_service import (
    SAFE_JOB_FAILURE_MESSAGE,
    cleanup_expired_guest_jobs,
    recover_stale_processing_jobs,
)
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
    if not settings.WORKER_PRELOAD_MODEL:
        return
    try:
        get_or_load_model(settings.DEFAULT_REMOVAL_MODEL)
    except Exception:
        logger.exception(
            "Failed to preload default AI model during worker_process_init",
            extra={"model_name": settings.DEFAULT_REMOVAL_MODEL},
        )


@worker_ready.connect
def _log_worker_ready(**_kwargs) -> None:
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


def _mark_job_failed(db, job: ProcessingJob, message: str = SAFE_JOB_FAILURE_MESSAGE) -> None:
    job.status = "failed"
    job.error_message = message
    job.completed_at = datetime.now(timezone.utc)
    db.commit()


@celery_app.task(
    bind=True,
    name="app.worker.tasks.process_background_removal",
    max_retries=2,
)
def process_background_removal(self, job_id: str) -> dict[str, str]:
    """Execute background-removal inference for a durable ProcessingJob."""
    db = SessionLocal()
    try:
        try:
            job_uuid = UUID(job_id)
        except ValueError:
            logger.warning("Invalid job_id received by worker", extra={"job_id": job_id})
            return {"status": "invalid_job_id"}

        job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_uuid))
        if job is None:
            logger.warning("Job not found in database", extra={"job_id": job_id})
            return {"status": "not_found"}

        # Idempotency guard: never re-process an already completed job.
        if job.status == "completed":
            logger.info("Skipping already completed job", extra={"job_id": job_id})
            return {"status": "completed", "job_id": job_id}

        job.status = "processing"
        job.attempts = (job.attempts or 0) + 1
        job.started_at = datetime.now(timezone.utc)
        db.commit()
        logger.info(
            "Job started",
            extra={"job_id": job_id, "model_name": job.model_name, "attempt": job.attempts},
        )

        original_image = None
        result_image = None
        output_buffer = None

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
                if job.image_id is None:
                    saved_image = save_completed_image(
                        db,
                        job.user_id,
                        job.original_filename,
                        original_bytes,
                        output_bytes,
                        job.content_type,
                        job.model_name,
                    )
                    job.image_id = saved_image.id
                    job.processed_storage_key = saved_image.processed_storage_key
                try:
                    delete_image(job.input_storage_key)
                except (OSError, StorageError) as exc:
                    logger.warning(
                        "Failed to delete staged input after job completion: %s",
                        type(exc).__name__,
                        extra={"job_id": job_id},
                    )
            else:
                processed_key = f"guests/{job.id}/processed.png"
                save_image(processed_key, output_bytes, content_type="image/png")
                job.processed_storage_key = processed_key

            job.status = "completed"
            job.error_message = None
            job.completed_at = datetime.now(timezone.utc)
            db.commit()

            logger.info(
                "Job completed",
                extra={"job_id": job_id, "model_name": job.model_name},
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
            logger.error(
                "Job failed permanently: %s",
                type(exc).__name__,
                extra={"job_id": job_id, "model_name": job.model_name},
            )
            job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_uuid))
            if job is not None:
                _mark_job_failed(db, job)
            return {"status": "failed", "job_id": job_id}

        except (SoftTimeLimitExceeded, Exception) as exc:
            db.rollback()
            retries = getattr(self.request, "retries", 0)
            max_retries = getattr(self, "max_retries", 2)
            if retries < max_retries and not isinstance(exc, SoftTimeLimitExceeded):
                logger.warning(
                    "Job transient failure; scheduling retry (%s/%s): %s",
                    retries + 1,
                    max_retries,
                    type(exc).__name__,
                    extra={"job_id": job_id, "model_name": job.model_name},
                )
                job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_uuid))
                if job is not None:
                    job.status = "queued"
                    db.commit()
                countdown = min(30, 5 * (retries + 1))
                raise self.retry(exc=exc, countdown=countdown)

            logger.exception(
                "Job failed after exhausting retries",
                extra={"job_id": job_id, "model_name": job.model_name},
            )
            job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_uuid))
            if job is not None:
                _mark_job_failed(db, job)
            return {"status": "failed", "job_id": job_id}

        finally:
            if output_buffer is not None:
                output_buffer.close()
            if result_image is not None:
                result_image.close()
            if original_image is not None:
                original_image.close()

    finally:
        db.close()


@celery_app.task(name="app.worker.tasks.recover_stale_jobs_task")
def recover_stale_jobs_task() -> dict[str, int]:
    """Periodic maintenance task to fail jobs stuck in 'processing'."""
    db = SessionLocal()
    try:
        recovered = recover_stale_processing_jobs(db)
        logger.info("Stale job recovery completed", extra={"recovered_count": recovered})
        return {"recovered": recovered}
    except Exception:
        db.rollback()
        logger.exception("Stale job recovery task failed")
        raise
    finally:
        db.close()


@celery_app.task(name="app.worker.tasks.cleanup_expired_guest_jobs_task")
def cleanup_expired_guest_jobs_task() -> dict[str, int]:
    """Periodic maintenance task to delete expired guest jobs and files."""
    db = SessionLocal()
    try:
        cleaned = cleanup_expired_guest_jobs(db)
        logger.info("Expired guest job cleanup completed", extra={"cleaned_count": cleaned})
        return {"cleaned": cleaned}
    except Exception:
        db.rollback()
        logger.exception("Expired guest job cleanup task failed")
        raise
    finally:
        db.close()
