import inspect
from io import BytesIO
import logging
from typing import Literal
import warnings

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from PIL import Image, UnidentifiedImageError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.logging import get_request_id
from app.core.metrics import JOBS_CREATED_TOTAL
from app.core.rate_limiter import enforce_remove_background_rate_limit
from app.db.database import get_db
from app.models.user import User
from app.schemas.job import JobSubmissionResponse
from app.services.job_service import (
    cleanup_failed_submission,
    mark_job_queued,
    stage_and_create_job,
)
from app.services.user_service import UserUnavailableError
from app.worker.tasks import process_background_removal

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_FILE_SIZE = 15 * 1024 * 1024
MAX_IMAGE_WIDTH = 4096
MAX_IMAGE_HEIGHT = 4096

ALLOWED_FORMATS = {
    "JPEG",
    "PNG",
    "WEBP",
}

FORMAT_CONTENT_TYPES = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}


@router.post(
    "/remove-background",
    response_model=JobSubmissionResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED,
)
async def remove_background(
    request: Request,
    file: UploadFile = File(...),
    model: Literal["inspyrenet", "birefnet", "birefnet_hr"] | None = Query(default=None),
    current_user: User | None = Depends(enforce_remove_background_rate_limit),
    db: Session = Depends(get_db),
):
    # --------------------------------------------------
    # 0. Enforce model allowlist before reading upload
    # --------------------------------------------------
    runtime_settings = getattr(request.app.state, "settings", settings)
    model_name = model or runtime_settings.DEFAULT_REMOVAL_MODEL
    if model_name not in runtime_settings.ALLOWED_REMOVAL_MODEL_LIST:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Model '{model_name}' is not enabled on this deployment.",
        )

    # --------------------------------------------------
    # 1. Validate uploaded file
    # --------------------------------------------------

    if not file.filename:
        raise HTTPException(
            status_code=400,
            detail="No filename was provided.",
        )

    image_bytes = await file.read(MAX_FILE_SIZE + 1)

    if not image_bytes:
        raise HTTPException(
            status_code=400,
            detail="The uploaded file is empty.",
        )

    if len(image_bytes) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail="Image size must not exceed 15 MB.",
        )

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)

            with Image.open(BytesIO(image_bytes)) as image:
                image_format = image.format

                if image_format not in ALLOWED_FORMATS:
                    raise HTTPException(
                        status_code=415,
                        detail="Only JPEG, PNG, and WebP images are supported.",
                    )

                width, height = image.size
                if width > MAX_IMAGE_WIDTH or height > MAX_IMAGE_HEIGHT:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Image dimensions must not exceed "
                            f"{MAX_IMAGE_WIDTH}×{MAX_IMAGE_HEIGHT} pixels"
                        ),
                    )

                image.verify()

    except (Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise HTTPException(
            status_code=400,
            detail="Image exceeds safe decompression limits.",
        )

    except UnidentifiedImageError:
        raise HTTPException(
            status_code=400,
            detail="The uploaded file is not a valid image.",
        )

    except OSError:
        raise HTTPException(
            status_code=400,
            detail="The image file is corrupted or cannot be decoded.",
        )

    # --------------------------------------------------
    # 2. Stage input image & create durable job record
    # --------------------------------------------------

    request_id = get_request_id()

    try:
        job, raw_guest_token = await run_in_threadpool(
            stage_and_create_job,
            db,
            user_id=current_user.id if current_user is not None else None,
            original_filename=file.filename,
            image_bytes=image_bytes,
            content_type=FORMAT_CONTENT_TYPES[image_format],
            model_name=model_name,
            request_id=request_id,
        )
    except UserUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is no longer available.",
        ) from exc
    except Exception as exc:
        logger.exception("Failed to stage background-removal job")
        raise HTTPException(
            status_code=500,
            detail="Could not stage image for processing. Please try again.",
        ) from exc

    # --------------------------------------------------
    # 3. Enqueue Celery background task
    # --------------------------------------------------

    try:
        apply_kwargs: dict[str, object] = {
            "args": [str(job.id)],
            "task_id": str(job.id),
        }
        if request_id:
            apply_params = inspect.signature(process_background_removal.apply_async).parameters
            if "headers" in apply_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in apply_params.values()
            ):
                apply_kwargs["headers"] = {"request_id": request_id}
        task = process_background_removal.apply_async(**apply_kwargs)
        await run_in_threadpool(mark_job_queued, db, job, str(task.id))
        caller_type = "authenticated" if current_user is not None else "guest"
        JOBS_CREATED_TOTAL.labels(model_name=model_name, caller_type=caller_type).inc()
    except Exception as exc:
        logger.error(
            "Failed to enqueue background-removal job %s: %s",
            job.id,
            type(exc).__name__,
        )
        await run_in_threadpool(cleanup_failed_submission, db, job)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Background removal queue is temporarily unavailable. Please try again.",
        ) from exc

    return JobSubmissionResponse(
        job_id=job.id,
        status=job.status,
        access_token=raw_guest_token,
    )
