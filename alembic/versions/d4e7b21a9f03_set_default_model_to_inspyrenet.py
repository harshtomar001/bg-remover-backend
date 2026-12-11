"""set default model to inspyrenet

Revision ID: d4e7b21a9f03
Revises: c3f8a91e4d02
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4e7b21a9f03"
down_revision: Union[str, Sequence[str], None] = "c3f8a91e4d02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("processing_jobs") as batch_op:
        batch_op.alter_column(
            "model_name",
            existing_type=sa.String(length=100),
            server_default="inspyrenet",
            existing_nullable=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("processing_jobs") as batch_op:
        batch_op.alter_column(
            "model_name",
            existing_type=sa.String(length=100),
            server_default="birefnet",
            existing_nullable=False,
        )
