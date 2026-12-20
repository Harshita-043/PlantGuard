"""Add plant_images gallery table and thumbnail_object_key to plants.

Revision ID: 0008_plant_gallery_and_thumbnail
Revises: 0007_plant_avatar
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "0008_plant_gallery_and_thumbnail"
down_revision: Union[str, None] = "0007_plant_avatar"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "plants",
        sa.Column("thumbnail_object_key", sa.String(512), nullable=True),
    )

    op.create_table(
        "plant_images",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "plant_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("plants.id", name="fk_plant_images_plant_id_plants", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("original_object_key", sa.String(512), nullable=False),
        sa.Column("thumbnail_object_key", sa.String(512), nullable=True),
        sa.Column("source_type", sa.String(32), server_default="manual_upload", nullable=False),
        sa.Column(
            "analysis_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analyses.id", name="fk_plant_images_analysis_id_analyses", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("image_metadata", sa.JSON().with_variant(postgresql.JSONB, "postgresql"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_plant_images_plant_id", "plant_images", ["plant_id"])
    op.create_index("ix_plant_images_analysis_id", "plant_images", ["analysis_id"])
    op.create_index("ix_plant_images_created_at", "plant_images", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_plant_images_created_at", table_name="plant_images")
    op.drop_index("ix_plant_images_analysis_id", table_name="plant_images")
    op.drop_index("ix_plant_images_plant_id", table_name="plant_images")
    op.drop_table("plant_images")
    op.drop_column("plants", "thumbnail_object_key")
