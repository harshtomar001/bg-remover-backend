from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class JobSubmissionResponse(BaseModel):
    job_id: UUID
    status: str
    access_token: str | None = None


class JobStatusResponse(BaseModel):
    job_id: UUID
    status: str
    created_at: datetime
    updated_at: datetime
    image_id: UUID | None = None
    result_url: str | None = None
    detail: str | None = None
