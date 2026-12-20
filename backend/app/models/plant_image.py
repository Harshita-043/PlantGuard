"""Persisted PlantImage entity for plant gallery and historical tracking."""
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, JSON, String, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.analysis import Analysis
    from app.models.plant import Plant


class PlantImage(Base):
    """Historical progress image or scan associated with a user's plant profile."""

    __tablename__ = "plant_images"
    __table_args__ = (
        Index("ix_plant_images_plant_id", "plant_id"),
        Index("ix_plant_images_analysis_id", "analysis_id"),
        Index("ix_plant_images_created_at", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    plant_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plants.id", name="fk_plant_images_plant_id_plants", ondelete="CASCADE"),
        nullable=False,
    )
    original_object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    thumbnail_object_key: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False, default="manual_upload")
    analysis_id: Mapped[Optional[UUID]] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analyses.id", name="fk_plant_images_analysis_id_analyses", ondelete="SET NULL"),
        nullable=True,
    )
    image_metadata: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    plant: Mapped["Plant"] = relationship(back_populates="images")
    analysis: Mapped[Optional["Analysis"]] = relationship()

