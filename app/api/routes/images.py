from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.api.dependencies import get_current_user
from app.db.database import get_db
from app.models.user import User
from app.schemas.image import ImageHistoryResponse, ImageResponse
from app.services.image_service import (
    delete_user_image,
    get_user_image,
    get_user_image_history,
    get_user_image_stream,
)
from app.services.image_storage_service import StorageError

PRIVATE_IMMUTABLE_CACHE_CONTROL = "private, max-age=31536000, immutable"

router = APIRouter(prefix="/images", tags=["Images"])


@router.get("/history", response_model=ImageHistoryResponse)
def image_history(
        page: int = Query(1, ge=1),
        page_size: int = Query(20, ge=1, le=100),
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    return get_user_image_history(
        db=db,
        user_id=current_user.id,
        page=page,
        page_size=page_size,
    )


@router.get("/{image_id}", response_model=ImageResponse)
def image_details(
        image_id: UUID,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    image = get_user_image(db, current_user.id, image_id)

    if image is None:
        raise HTTPException(status_code=404, detail="Image not found.")

    return image


@router.delete("/{image_id}")
async def delete_image_endpoint(
        image_id: UUID,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    try:
        deleted = await run_in_threadpool(delete_user_image, db, current_user.id, image_id)
    except StorageError as exc:
        raise HTTPException(
            status_code=503,
            detail="Storage service temporarily unavailable.",
        ) from exc

    if not deleted:
        raise HTTPException(status_code=404, detail="Image not found.")

    return {"message": "Image deleted successfully."}


async def _stream_user_image(
    *,
    db: Session,
    user_id: UUID,
    image_id: UUID,
    variant: str,
) -> StreamingResponse:
    try:
        result = await run_in_threadpool(
            get_user_image_stream,
            db=db,
            user_id=user_id,
            image_id=image_id,
            variant=variant,
        )
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Image file not found.",
        ) from exc
    except StorageError as exc:
        raise HTTPException(
            status_code=503,
            detail="Storage service temporarily unavailable.",
        ) from exc

    if result is None:
        raise HTTPException(
            status_code=404,
            detail="Image not found.",
        )

    stream, content_type = result
    headers = {"Cache-Control": PRIVATE_IMMUTABLE_CACHE_CONTROL}
    return StreamingResponse(
        stream.iter_chunks(),
        media_type=content_type,
        headers=headers,
        background=BackgroundTask(stream.close),
    )


@router.get("/{image_id}/original")
async def get_original_image(
        image_id: UUID,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    return await _stream_user_image(
        db=db,
        user_id=current_user.id,
        image_id=image_id,
        variant="original",
    )


@router.get("/{image_id}/processed")
async def get_processed_image(
        image_id: UUID,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    return await _stream_user_image(
        db=db,
        user_id=current_user.id,
        image_id=image_id,
        variant="processed",
    )