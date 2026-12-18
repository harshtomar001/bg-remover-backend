"""add last_enqueued_at to processing_jobs

Revision ID: e5f9c32b1a04
Revises: d4e7b21a9f03
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e5f9c32b1a04"
down_revision: Union[str, Sequence[str], None] = "d4e7b21a9f03"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "processing_jobs",
        sa.Column("last_enqueued_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_processing_jobs_status_last_enqueued_at",
        "processing_jobs",
        ["status", "last_enqueued_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_processing_jobs_status_last_enqueued_at",
        table_name="processing_jobs",
    )
    op.drop_column("processing_jobs", "last_enqueued_at")
