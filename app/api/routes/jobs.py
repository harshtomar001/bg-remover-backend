from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.api.dependencies import get_optional_current_user
from app.db.database import get_db
from app.models.user import User
from app.schemas.job import JobStatusResponse
from app.services.image_storage_service import StorageError, open_image_stream
from app.services.job_service import (
    SAFE_JOB_FAILURE_MESSAGE,
    get_authorized_job,
    is_job_expired,
)

router = APIRouter(prefix="/jobs")


@router.get(
    "/{job_id}",
    response_model=JobStatusResponse,
    response_model_exclude_none=True,
)
def get_job_status(
    job_id: UUID,
    current_user: User | None = Depends(get_optional_current_user),
    x_job_token: str | None = Header(default=None, alias="X-Job-Token"),
    db: Session = Depends(get_db),
):
    job = get_authorized_job(
        db,
        job_id=job_id,
        user_id=current_user.id if current_user is not None else None,
        guest_token=x_job_token,
    )
    if job is None or is_job_expired(job):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job not found.",
        )

    if job.status == "completed":
        return JobStatusResponse(
            job_id=job.id,
            status=job.status,
            created_at=job.created_at,
            updated_at=job.updated_at,
            image_id=job.image_id,
            result_url=f"/api/v1/jobs/{job.id}/result",
        )

    if job.status == "failed":
        return JobStatusResponse(
            job_id=job.id,
            status=job.status,
            created_at=job.created_at,
            updated_at=job.updated_at,
            detail=SAFE_JOB_FAILURE_MESSAGE,
        )

    return JobStatusResponse(
        job_id=job.id,
        status=job.status,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


@router.get("/{job_id}/result")
async def get_job_result(
    job_id: UUID,
    current_user: User | None = Depends(get_optional_current_user),
    x_job_token: str | None = Header(default=None, alias="X-Job-Token"),
    db: Session = Depends(get_db),
):
    job = get_authorized_job(
        db,
        job_id=job_id,
        user_id=current_user.id if current_user is not None else None,
        guest_token=x_job_token,
    )
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job not found.",
        )

    if is_job_expired(job):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Guest job result has expired.",
        )

    if job.status == "failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=SAFE_JOB_FAILURE_MESSAGE,
        )

    if job.status != "completed" or not job.processed_storage_key:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Job processing is not complete yet.",
        )

    try:
        stream = await run_in_threadpool(open_image_stream, job.processed_storage_key)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Processed image not found.",
        ) from exc
    except StorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Storage service temporarily unavailable.",
        ) from exc

    headers: dict[str, str] = {
        "Content-Disposition": 'attachment; filename="background_removed.png"',
        "Cache-Control": (
            "private, max-age=31536000, immutable"
            if job.user_id is not None
            else "private, no-store"
        ),
    }
    if job.image_id is not None:
        headers["X-Image-ID"] = str(job.image_id)

    return StreamingResponse(
        stream.iter_chunks(),
        media_type="image/png",
        headers=headers,
        background=BackgroundTask(stream.close),
    )
