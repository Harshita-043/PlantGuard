"""Add image_object_key to plants for plant avatar support.

Revision ID: 0007_plant_avatar
Revises: 0006_plants
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0007_plant_avatar"
down_revision: Union[str, None] = "0006_plants"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "plants",
        sa.Column("image_object_key", sa.String(512), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("plants", "image_object_key")
