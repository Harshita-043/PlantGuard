"""Application implementation of PlantManagementService (V1, V2, V3, and V4).

Encapsulates all plant profile CRUD, user ownership validation, scan association persistence,
database-level pagination, automatic square thumbnails, plant image gallery, scan-to-avatar,
scan history, plant health timeline, severity progression, disease history, analytics, and scan comparison.
"""
from datetime import datetime, timezone
import logging
from typing import Annotated, Any, Dict, List, Optional, Tuple
from uuid import UUID, uuid4

from fastapi import Depends
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.image_processing import (
    ImageProcessingError,
    InvalidImageError,
    generate_square_thumbnail,
    validate_image_bytes,
)
from app.models.analysis import Analysis
from app.models.plant import Plant
from app.models.plant_image import PlantImage
from app.schemas.analysis_lifecycle import AnalysisLifecycleResponse
from app.schemas.inference import FullScanResult
from app.schemas.plant import (
    PaginatedPlantImageResponse,
    PaginatedPlantResponse,
    PaginatedPlantScanHistoryResponse,
    PaginatedTimelineResponse,
    PlantAnalyticsResponse,
    PlantCreate,
    PlantDetailResponse,
    PlantDiseaseHistoryResponse,
    PlantDiseaseRecord,
    PlantImageResponse,
    PlantResponse,
    PlantScanSummaryResponse,
    PlantSeverityObservation,
    PlantSeverityProgressionResponse,
    PlantUpdate,
    ScanComparisonDetail,
    ScanComparisonResponse,
    TimelineEventResponse,
)
from app.services.interfaces.plant_management import (
    AnalysisScanNotFoundError,
    ImageDeleteForbiddenError,
    IncompatibleScanComparisonError,
    InvalidPaginationError,
    InvalidScanAssetError,
    PlantAvatarNotFoundError,
    PlantImageNotFoundError,
    PlantManagementService,
    PlantNotFoundError,
    ScanNotAssociatedWithPlantError,
)
from app.storage import (
    ObjectNotFound,
    ObjectStorage,
    StorageConfigurationError,
    StorageError,
    create_object_storage,
)
from app.storage.keys import validate_object_key

logger = logging.getLogger(__name__)


def _to_analysis_response(analysis: Analysis) -> AnalysisLifecycleResponse:
    """Map an Analysis ORM model to the AnalysisLifecycleResponse contract."""
    validated_result = None
    if analysis.result_data:
        try:
            validated_result = FullScanResult.model_validate(analysis.result_data)
        except Exception:
            logger.warning(
                "Analysis %s result_data could not be parsed as FullScanResult; leaving as unparsed",
                analysis.id,
            )
            validated_result = None

    return AnalysisLifecycleResponse(
        analysis_id=analysis.id,
        plant_id=analysis.plant_id,
        status=analysis.status,
        created_at=analysis.created_at,
        image_content_type=analysis.image_content_type,
        image_size_bytes=analysis.image_size_bytes,
        result_available=analysis.result_data is not None,
        result=validated_result,
        failure=analysis.failure_data,
    )


class ApplicationPlantManagementService(PlantManagementService):
    """Production implementation of PlantManagementService backed by SQLAlchemy and ObjectStorage."""

    def __init__(self, db: Session, storage: Optional[ObjectStorage] = None) -> None:
        self.db = db
        self.storage = storage

    def _get_storage(self) -> ObjectStorage:
        """Resolve storage adapter or fail gracefully with StorageConfigurationError."""
        if self.storage is not None:
            return self.storage
        return create_object_storage()

    def _get_owned_plant_entity(self, plant_id: UUID, user_id: UUID) -> Plant:
        """Fetch plant verifying ownership, raising PlantNotFoundError on missing/unauthorized."""
        plant = self.db.scalar(
            select(Plant).where(Plant.id == plant_id, Plant.user_id == user_id)
        )
        if plant is None:
            raise PlantNotFoundError(f"Plant {plant_id} not found or not owned by user {user_id}")
        return plant

    def _get_scans_for_plant(self, plant_id: UUID, user_id: UUID) -> List[Analysis]:
        """Fetch all analyses associated with a plant owned by user, sorted newest first."""
        return list(
            self.db.scalars(
                select(Analysis)
                .where(Analysis.plant_id == plant_id, Analysis.user_id == user_id)
                .order_by(Analysis.created_at.desc())
            ).all()
        )

    def _resolve_url(self, object_key: Optional[str], fallback_path: str) -> Optional[str]:
        """Generate a signed download URL or fall back to an authenticated API proxy route."""
        if not object_key:
            return None
        try:
            storage = self._get_storage()
            url = storage.create_download_url(object_key, expires_in=300)
            if url:
                return url
        except Exception:
            pass
        return fallback_path

    def _build_plant_response(self, plant: Plant, scans: Optional[List[Analysis]] = None) -> PlantResponse:
        """Construct PlantResponse schema including scan count, health status, and avatar/thumb URLs."""
        if scans is None:
            scans = self._get_scans_for_plant(plant.id, plant.user_id)

        latest = scans[0] if scans else None
        latest_status = None
        if latest and latest.result_data:
            summary = latest.result_data.get("plant_summary") or {}
            latest_status = summary.get("health_status")

        image_url = self._resolve_url(plant.image_object_key, f"/api/v1/plants/{plant.id}/image")
        thumbnail_url = self._resolve_url(plant.thumbnail_object_key, f"/api/v1/plants/{plant.id}/thumbnail")

        return PlantResponse(
            id=plant.id,
            user_id=plant.user_id,
            name=plant.name,
            species=plant.species,
            location=plant.location,
            notes=plant.notes,
            created_at=plant.created_at,
            updated_at=plant.updated_at,
            total_scans=len(scans),
            health_status=latest_status,
            latest_analysis=_to_analysis_response(latest) if latest else None,
            image_object_key=plant.image_object_key,
            image_url=image_url,
            thumbnail_object_key=plant.thumbnail_object_key,
            thumbnail_url=thumbnail_url,
        )

    def _build_gallery_image_response(self, image: PlantImage) -> PlantImageResponse:
        """Construct PlantImageResponse with secure asset URLs."""
        orig_url = self._resolve_url(
            image.original_object_key,
            f"/api/v1/plants/{image.plant_id}/gallery/{image.id}/original",
        )
        thumb_url = self._resolve_url(
            image.thumbnail_object_key,
            f"/api/v1/plants/{image.plant_id}/gallery/{image.id}/thumbnail",
        )
        return PlantImageResponse(
            id=image.id,
            plant_id=image.plant_id,
            original_object_key=image.original_object_key,
            thumbnail_object_key=image.thumbnail_object_key,
            original_url=orig_url,
            thumbnail_url=thumb_url,
            source_type=image.source_type,
            analysis_id=image.analysis_id,
            created_at=image.created_at,
            image_metadata=image.image_metadata,
        )

    def _is_object_key_referenced(self, object_key: str, exclude_plant_id: Optional[UUID] = None) -> bool:
        """Check if an object key is referenced by any other entity (Analysis, PlantImage, or Plant)."""
        # Check Analysis records
        analysis_count = self.db.scalar(
            select(func.count(Analysis.id)).where(Analysis.image_object_key == object_key)
        ) or 0
        if analysis_count > 0:
            return True

        # Check PlantImage records
        gallery_count = self.db.scalar(
            select(func.count(PlantImage.id)).where(
                or_(
                    PlantImage.original_object_key == object_key,
                    PlantImage.thumbnail_object_key == object_key,
                )
            )
        ) or 0
        if gallery_count > 0:
            return True

        # Check Plant records
        plant_query = select(func.count(Plant.id)).where(
            or_(
                Plant.image_object_key == object_key,
                Plant.thumbnail_object_key == object_key,
            )
        )
        if exclude_plant_id:
            plant_query = plant_query.where(Plant.id != exclude_plant_id)
        plant_count = self.db.scalar(plant_query) or 0
        return plant_count > 0

    def create_plant(self, user_id: UUID, payload: PlantCreate) -> PlantResponse:
        """Register a new plant profile owned by user_id."""
        plant = Plant(
            user_id=user_id,
            name=payload.name,
            species=payload.species,
            location=payload.location,
            notes=payload.notes,
        )
        self.db.add(plant)
        self.db.commit()
        self.db.refresh(plant)
        return self._build_plant_response(plant, scans=[])

    def get_plant(self, plant_id: UUID, user_id: UUID) -> PlantResponse:
        """Retrieve plant profile by ID enforcing user ownership."""
        plant = self._get_owned_plant_entity(plant_id, user_id)
        return self._build_plant_response(plant)

    def get_plant_detail(self, plant_id: UUID, user_id: UUID) -> PlantDetailResponse:
        """Retrieve detailed plant profile with scan history and health trend."""
        plant = self._get_owned_plant_entity(plant_id, user_id)
        scans = self._get_scans_for_plant(plant.id, user_id)

        trend: List[Dict[str, Any]] = []
        latest_status = None

        if scans:
            for s in reversed(scans):
                if s.status == "completed" and s.result_data:
                    summary = s.result_data.get("plant_summary") or {}
                    score = summary.get("overall_health_score")
                    h_status = summary.get("health_status")
                    avg_sev = summary.get("average_severity_percentage")
                    if score is not None:
                        trend.append({
                            "analysis_id": str(s.id),
                            "timestamp": s.created_at.isoformat(),
                            "health_score": float(score),
                            "health_status": h_status,
                            "severity_percentage": float(avg_sev) if avg_sev is not None else None,
                        })
            latest = scans[0]
            if latest.result_data:
                summary = latest.result_data.get("plant_summary") or {}
                latest_status = summary.get("health_status")
        else:
            latest = None

        base_response = self._build_plant_response(plant, scans=scans)

        return PlantDetailResponse(
            id=base_response.id,
            user_id=base_response.user_id,
            name=base_response.name,
            species=base_response.species,
            location=base_response.location,
            notes=base_response.notes,
            created_at=base_response.created_at,
            updated_at=base_response.updated_at,
            total_scans=base_response.total_scans,
            health_status=base_response.health_status,
            latest_analysis=base_response.latest_analysis,
            image_object_key=base_response.image_object_key,
            image_url=base_response.image_url,
            thumbnail_object_key=base_response.thumbnail_object_key,
            thumbnail_url=base_response.thumbnail_url,
            recent_scans=[_to_analysis_response(s) for s in scans[:10]],
            health_trend=trend,
        )

    def list_user_plants(
        self, user_id: UUID, limit: int = 20, offset: int = 0
    ) -> PaginatedPlantResponse:
        """List plants owned by user_id with database-level pagination and stable ordering."""
        if limit < 1 or limit > 100 or offset < 0:
            raise InvalidPaginationError(
                f"Invalid pagination parameters: limit={limit} (must be 1-100), offset={offset} (must be >= 0)"
            )

        total = self.db.scalar(
            select(func.count(Plant.id)).where(Plant.user_id == user_id)
        ) or 0

        plants = self.db.scalars(
            select(Plant)
            .where(Plant.user_id == user_id)
            .order_by(Plant.created_at.desc(), Plant.id.desc())
            .limit(limit)
            .offset(offset)
        ).all()

        items = [self._build_plant_response(p) for p in plants]
        has_more = (offset + len(items)) < total

        return PaginatedPlantResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
            has_more=has_more,
        )

    def update_plant(self, plant_id: UUID, user_id: UUID, payload: PlantUpdate) -> PlantResponse:
        """Update metadata fields on an owned plant profile."""
        plant = self._get_owned_plant_entity(plant_id, user_id)
        for field in payload.model_fields_set:
            setattr(plant, field, getattr(payload, field))
        self.db.commit()
        self.db.refresh(plant)
        return self._build_plant_response(plant)

    def delete_plant(self, plant_id: UUID, user_id: UUID) -> None:
        """Safely delete plant profile, preserving analysis history and removing owned avatar/gallery objects."""
        plant = self._get_owned_plant_entity(plant_id, user_id)
        avatar_key = plant.image_object_key
        thumb_key = plant.thumbnail_object_key

        # Collect gallery images for safe object cleanup
        gallery_images = list(
            self.db.scalars(select(PlantImage).where(PlantImage.plant_id == plant.id)).all()
        )

        # Explicitly detach analyses to guarantee preservation across all database dialects
        analyses = self.db.scalars(
            select(Analysis).where(Analysis.plant_id == plant.id)
        ).all()
        for analysis in analyses:
            analysis.plant_id = None

        self.db.delete(plant)
        self.db.commit()

        # Clean up storage objects that are not referenced elsewhere
        storage = self._get_storage()
        for key in (avatar_key, thumb_key):
            if key and not self._is_object_key_referenced(key):
                try:
                    storage.delete(key)
                except Exception:
                    logger.warning("Failed to clean up avatar key %s on plant deletion", key)

        for img in gallery_images:
            if img.source_type == "manual_upload":
                for k in (img.original_object_key, img.thumbnail_object_key):
                    if k and not self._is_object_key_referenced(k):
                        try:
                            storage.delete(k)
                        except Exception:
                            logger.warning("Failed to clean up gallery key %s on plant deletion", k)

    def associate_scan(self, plant_id: UUID, analysis_id: UUID, user_id: UUID) -> AnalysisLifecycleResponse:
        """Link an owned analysis scan to an owned plant profile."""
        plant = self._get_owned_plant_entity(plant_id, user_id)
        analysis = self.db.scalar(
            select(Analysis).where(Analysis.id == analysis_id, Analysis.user_id == user_id)
        )
        if analysis is None:
            raise AnalysisScanNotFoundError(
                f"Analysis {analysis_id} not found or not owned by user {user_id}"
            )
        analysis.plant_id = plant.id
        self.db.commit()
        self.db.refresh(analysis)
        return _to_analysis_response(analysis)

    def disassociate_scan(self, plant_id: UUID, analysis_id: UUID, user_id: UUID) -> AnalysisLifecycleResponse:
        """Unlink an owned analysis scan from a plant profile."""
        self._get_owned_plant_entity(plant_id, user_id)
        analysis = self.db.scalar(
            select(Analysis).where(Analysis.id == analysis_id, Analysis.user_id == user_id)
        )
        if analysis is None or analysis.plant_id != plant_id:
            raise ScanNotAssociatedWithPlantError(
                f"Analysis {analysis_id} is not associated with plant {plant_id}"
            )
        analysis.plant_id = None
        self.db.commit()
        self.db.refresh(analysis)
        return _to_analysis_response(analysis)

    def upload_avatar(
        self, plant_id: UUID, user_id: UUID, image_bytes: bytes, content_type: str
    ) -> PlantResponse:
        """Upload and assign a primary avatar image and generated square thumbnail for an owned plant."""
        plant = self._get_owned_plant_entity(plant_id, user_id)
        old_avatar_key = plant.image_object_key
        old_thumb_key = plant.thumbnail_object_key

        # Validate image content
        validate_image_bytes(image_bytes)

        # Generate 128x128 square thumbnail
        thumb_bytes, thumb_type = generate_square_thumbnail(image_bytes)

        orig_key = validate_object_key(f"users/{user_id}/plants/{plant_id}/avatar_{uuid4().hex}")
        thumb_key = validate_object_key(f"users/{user_id}/plants/{plant_id}/avatar_thumb_{uuid4().hex}")
        storage = self._get_storage()

        # Write original
        stored_orig = storage.put(image_bytes, object_key=orig_key, content_type=content_type)
        if stored_orig != orig_key or not storage.exists(orig_key):
            raise StorageError("Uploaded avatar image could not be verified in storage")

        # Write thumbnail
        try:
            stored_thumb = storage.put(thumb_bytes, object_key=thumb_key, content_type=thumb_type)
            if stored_thumb != thumb_key or not storage.exists(thumb_key):
                raise StorageError("Generated thumbnail could not be verified in storage")
        except Exception:
            try:
                storage.delete(orig_key)
            except Exception:
                pass
            raise

        plant.image_object_key = orig_key
        plant.thumbnail_object_key = thumb_key
        try:
            self.db.commit()
            self.db.refresh(plant)
        except Exception:
            self.db.rollback()
            try:
                storage.delete(orig_key)
                storage.delete(thumb_key)
            except Exception:
                pass
            raise

        # Reference-aware cleanup of old keys
        for old_k in (old_avatar_key, old_thumb_key):
            if old_k and old_k != orig_key and not self._is_object_key_referenced(old_k, exclude_plant_id=plant.id):
                try:
                    storage.delete(old_k)
                except Exception:
                    logger.warning("Failed to delete old avatar key %s", old_k)

        return self._build_plant_response(plant)

    def remove_avatar(self, plant_id: UUID, user_id: UUID) -> PlantResponse:
        """Remove and clean up the primary avatar image and thumbnail for an owned plant."""
        plant = self._get_owned_plant_entity(plant_id, user_id)
        old_orig = plant.image_object_key
        old_thumb = plant.thumbnail_object_key

        if old_orig is None and old_thumb is None:
            return self._build_plant_response(plant)

        plant.image_object_key = None
        plant.thumbnail_object_key = None
        self.db.commit()
        self.db.refresh(plant)

        storage = self._get_storage()
        for k in (old_orig, old_thumb):
            if k and not self._is_object_key_referenced(k, exclude_plant_id=plant.id):
                try:
                    storage.delete(k)
                except Exception:
                    logger.warning("Failed to delete avatar key %s from storage", k)

        return self._build_plant_response(plant)

    def get_avatar_asset(self, plant_id: UUID, user_id: UUID) -> Tuple[bytes, str]:
        """Retrieve raw original avatar bytes and content type for an owned plant."""
        plant = self._get_owned_plant_entity(plant_id, user_id)
        if not plant.image_object_key:
            raise PlantAvatarNotFoundError(f"Plant {plant_id} does not have an avatar image")

        storage = self._get_storage()
        stored = storage.get(plant.image_object_key)
        return stored.content, stored.content_type or "image/jpeg"

    def get_avatar_thumbnail_asset(self, plant_id: UUID, user_id: UUID) -> Tuple[bytes, str]:
        """Retrieve raw thumbnail avatar bytes and content type for an owned plant."""
        plant = self._get_owned_plant_entity(plant_id, user_id)
        thumb_key = plant.thumbnail_object_key
        if not thumb_key:
            raise PlantAvatarNotFoundError(f"Plant {plant_id} does not have an avatar thumbnail")

        storage = self._get_storage()
        stored = storage.get(thumb_key)
        return stored.content, stored.content_type or "image/jpeg"

    def upload_gallery_image(
        self,
        plant_id: UUID,
        user_id: UUID,
        image_bytes: bytes,
        content_type: str,
        metadata: Optional[dict] = None,
    ) -> PlantImageResponse:
        """Upload a progress image to the plant gallery with an auto-generated thumbnail."""
        plant = self._get_owned_plant_entity(plant_id, user_id)

        # Validate image content
        width, height, fmt = validate_image_bytes(image_bytes)

        # Generate 128x128 thumbnail
        thumb_bytes, thumb_type = generate_square_thumbnail(image_bytes)

        img_id = uuid4()
        orig_key = validate_object_key(f"users/{user_id}/plants/{plant_id}/gallery/original_{img_id.hex}")
        thumb_key = validate_object_key(f"users/{user_id}/plants/{plant_id}/gallery/thumb_{img_id.hex}")
        storage = self._get_storage()

        # Write original
        stored_orig = storage.put(image_bytes, object_key=orig_key, content_type=content_type)
        if stored_orig != orig_key or not storage.exists(orig_key):
            raise StorageError("Uploaded gallery image could not be verified in storage")

        # Write thumbnail
        try:
            stored_thumb = storage.put(thumb_bytes, object_key=thumb_key, content_type=thumb_type)
            if stored_thumb != thumb_key or not storage.exists(thumb_key):
                raise StorageError("Generated gallery thumbnail could not be verified in storage")
        except Exception:
            try:
                storage.delete(orig_key)
            except Exception:
                pass
            raise

        meta = dict(metadata or {})
        meta.update({"width": width, "height": height, "format": fmt})

        gallery_image = PlantImage(
        id=img_id,
        plant_id=plant.id,
        original_object_key=orig_key,
        thumbnail_object_key=thumb_key,
        source_type="manual_upload",
        analysis_id=None,
        image_metadata=meta,
        created_at=datetime.now(timezone.utc),
        )
        self.db.add(gallery_image)
        try:
            self.db.commit()
            self.db.refresh(gallery_image)
        except Exception:
            self.db.rollback()
            try:
                storage.delete(orig_key)
                storage.delete(thumb_key)
            except Exception:
                pass
            raise

        return self._build_gallery_image_response(gallery_image)

    def list_gallery_images(
        self, plant_id: UUID, user_id: UUID, limit: int = 20, offset: int = 0
    ) -> PaginatedPlantImageResponse:
        """List historical gallery images for an owned plant, ordered chronologically newest first."""
        self._get_owned_plant_entity(plant_id, user_id)

        if limit < 1 or limit > 100 or offset < 0:
            raise InvalidPaginationError(
                f"Invalid pagination parameters: limit={limit} (1-100), offset={offset} (>= 0)"
            )

        total = self.db.scalar(
            select(func.count(PlantImage.id)).where(PlantImage.plant_id == plant_id)
        ) or 0

        images = self.db.scalars(
            select(PlantImage)
            .where(PlantImage.plant_id == plant_id)
            .order_by(PlantImage.created_at.desc(), PlantImage.id.desc())
            .limit(limit)
            .offset(offset)
        ).all()

        items = [self._build_gallery_image_response(img) for img in images]
        has_more = (offset + len(items)) < total

        return PaginatedPlantImageResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
            has_more=has_more,
        )

    def delete_gallery_image(self, plant_id: UUID, image_id: UUID, user_id: UUID) -> None:
        """Delete a manual gallery image, preventing accidental deletion of analysis scans."""
        self._get_owned_plant_entity(plant_id, user_id)

        image = self.db.scalar(
            select(PlantImage).where(PlantImage.id == image_id, PlantImage.plant_id == plant_id)
        )
        if image is None:
            raise PlantImageNotFoundError(f"Gallery image {image_id} not found on plant {plant_id}")

        if image.source_type == "scan" or image.analysis_id is not None:
            raise ImageDeleteForbiddenError(
                "Cannot delete scan-associated gallery images; historical analysis records are preserved"
            )

        orig_k = image.original_object_key
        thumb_k = image.thumbnail_object_key

        self.db.delete(image)
        self.db.commit()

        storage = self._get_storage()
        for k in (orig_k, thumb_k):
            if k and not self._is_object_key_referenced(k):
                try:
                    storage.delete(k)
                except Exception:
                    logger.warning("Failed to delete gallery image object %s", k)

    def get_gallery_image_asset(
        self, plant_id: UUID, image_id: UUID, user_id: UUID, kind: str = "original"
    ) -> Tuple[bytes, str]:
        """Retrieve raw bytes and content type for a gallery image ('original' or 'thumbnail')."""
        self._get_owned_plant_entity(plant_id, user_id)

        image = self.db.scalar(
            select(PlantImage).where(PlantImage.id == image_id, PlantImage.plant_id == plant_id)
        )
        if image is None:
            raise PlantImageNotFoundError(f"Gallery image {image_id} not found on plant {plant_id}")

        key = image.thumbnail_object_key if kind == "thumbnail" else image.original_object_key
        if not key:
            raise PlantImageNotFoundError(f"Requested {kind} image asset not found for {image_id}")

        storage = self._get_storage()
        stored = storage.get(key)
        return stored.content, stored.content_type or "image/jpeg"

    def scan_to_avatar(
        self,
        plant_id: UUID,
        analysis_id: UUID,
        user_id: UUID,
        asset_key: Optional[str] = None,
    ) -> PlantResponse:
        """Assign an existing owned scan asset to be the plant's avatar with thumbnail generation."""
        plant = self._get_owned_plant_entity(plant_id, user_id)

        analysis = self.db.scalar(
            select(Analysis).where(Analysis.id == analysis_id, Analysis.user_id == user_id)
        )
        if analysis is None:
            raise AnalysisScanNotFoundError(
                f"Analysis {analysis_id} not found or not owned by user {user_id}"
            )

        # Enforce plant association
        if analysis.plant_id is not None and analysis.plant_id != plant_id:
            raise ScanNotAssociatedWithPlantError(
                f"Analysis {analysis_id} belongs to a different plant"
            )

        # If analysis was unassociated, link it to this plant
        if analysis.plant_id is None:
            analysis.plant_id = plant.id

        # Determine target asset key
        if asset_key:
            allowed_prefixes = (
                f"users/{user_id}/analyses/{analysis_id}/",
                f"analyses/{analysis_id}/",
            )
            if asset_key != analysis.image_object_key and not asset_key.startswith(allowed_prefixes):
                raise InvalidScanAssetError(
                    f"Asset key {asset_key} does not belong to analysis {analysis_id}"
                )
            target_key = asset_key
        else:
            target_key = analysis.image_object_key

        storage = self._get_storage()
        if not storage.exists(target_key):
            raise InvalidScanAssetError(f"Scan asset {target_key} does not exist in storage")

        stored_scan = storage.get(target_key)
        validate_image_bytes(stored_scan.content)

        # Generate fresh 128x128 square thumbnail for avatar
        thumb_bytes, thumb_type = generate_square_thumbnail(stored_scan.content)
        thumb_key = validate_object_key(
            f"users/{user_id}/plants/{plant_id}/avatar_thumb_{uuid4().hex}"
        )
        storage.put(thumb_bytes, object_key=thumb_key, content_type=thumb_type)

        old_avatar = plant.image_object_key
        old_thumb = plant.thumbnail_object_key

        plant.image_object_key = target_key
        plant.thumbnail_object_key = thumb_key

        # Ensure a gallery entry exists representing this scan
        existing_gallery = self.db.scalar(
            select(PlantImage).where(
                PlantImage.plant_id == plant.id,
                PlantImage.analysis_id == analysis.id,
                PlantImage.original_object_key == target_key,
            )
        )
        if existing_gallery is None:
            gallery_entry = PlantImage(
                plant_id=plant.id,
                original_object_key=target_key,
                thumbnail_object_key=thumb_key,
                source_type="scan",
                analysis_id=analysis.id,
                image_metadata={"scan_to_avatar": True},
            )
            self.db.add(gallery_entry)

        try:
            self.db.commit()
            self.db.refresh(plant)
        except Exception:
            self.db.rollback()
            try:
                storage.delete(thumb_key)
            except Exception:
                pass
            raise

        # Clean up old keys if unreferenced and not part of an analysis
        for k in (old_avatar, old_thumb):
            if (
                k
                and k != target_key
                and k != thumb_key
                and not self._is_object_key_referenced(k, exclude_plant_id=plant.id)
            ):
                try:
                    storage.delete(k)
                except Exception:
                    logger.warning("Failed to clean up old avatar key %s", k)

        return self._build_plant_response(plant)

    def _extract_scan_summary(self, scan: Analysis) -> PlantScanSummaryResponse:
        """Map an Analysis ORM row to a compact, structured PlantScanSummaryResponse."""
        diag = None
        conf = None
        sev = None
        h_status = None
        is_ood = None

        if scan.result_data:
            summary = scan.result_data.get("plant_summary") or {}
            diag = summary.get("primary_diagnosis")
            h_status = summary.get("health_status")
            raw_sev = summary.get("average_severity_percentage")
            if raw_sev is not None and isinstance(raw_sev, (int, float)):
                sev = round(float(raw_sev), 2)
            leaves = scan.result_data.get("leaves") or []
            if leaves:
                first_leaf = leaves[0]
                cls_data = first_leaf.get("classification") or {}
                if cls_data and "confidence" in cls_data and cls_data["confidence"] is not None:
                    conf = round(float(cls_data["confidence"]), 4)
                for leaf in leaves:
                    ood_data = leaf.get("ood") or {}
                    if ood_data.get("is_ood") or ood_data.get("status") == "ood_detected":
                        is_ood = True
                        break
                if is_ood is None:
                    is_ood = False

        image_url = self._resolve_url(scan.image_object_key, f"/api/v1/analyses/{scan.id}/image")

        return PlantScanSummaryResponse(
            analysis_id=scan.id,
            plant_id=scan.plant_id or UUID("00000000-0000-0000-0000-000000000000"),
            created_at=scan.created_at,
            completed_at=scan.completed_at,
            status=scan.status,
            processing_time_ms=scan.processing_time_ms,
            primary_diagnosis=diag,
            confidence=conf,
            severity_percentage=sev,
            is_ood=is_ood,
            health_status=h_status,
            image_object_key=scan.image_object_key,
            image_url=image_url,
        )

    def get_plant_scan_history(
        self,
        plant_id: UUID,
        user_id: UUID,
        limit: int = 20,
        offset: int = 0,
        status_filter: Optional[str] = None,
    ) -> PaginatedPlantScanHistoryResponse:
        """Retrieve paginated scan history for an owned plant, ordered newest first."""
        self._get_owned_plant_entity(plant_id, user_id)

        if limit < 1 or limit > 100 or offset < 0:
            raise InvalidPaginationError(
                f"Invalid pagination parameters: limit={limit} (1-100), offset={offset} (>= 0)"
            )

        query = select(Analysis).where(Analysis.plant_id == plant_id, Analysis.user_id == user_id)
        count_query = select(func.count(Analysis.id)).where(
            Analysis.plant_id == plant_id, Analysis.user_id == user_id
        )

        if status_filter:
            query = query.where(Analysis.status == status_filter)
            count_query = count_query.where(Analysis.status == status_filter)

        total = self.db.scalar(count_query) or 0
        scans = self.db.scalars(
            query.order_by(Analysis.created_at.desc(), Analysis.id.desc())
            .limit(limit)
            .offset(offset)
        ).all()

        items = [self._extract_scan_summary(s) for s in scans]
        has_more = (offset + len(items)) < total

        return PaginatedPlantScanHistoryResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
            has_more=has_more,
        )

    def get_plant_timeline(
        self, plant_id: UUID, user_id: UUID, limit: int = 50, offset: int = 0
    ) -> PaginatedTimelineResponse:
        """Retrieve a chronological timeline of persisted plant events (registration, scans, gallery)."""
        plant = self._get_owned_plant_entity(plant_id, user_id)

        if limit < 1 or limit > 100 or offset < 0:
            raise InvalidPaginationError(
                f"Invalid pagination parameters: limit={limit} (1-100), offset={offset} (>= 0)"
            )

        events: List[TimelineEventResponse] = []

        # 1. Plant Registration
        events.append(
            TimelineEventResponse(
                event_id=f"plant-reg-{plant.id}",
                event_type="plant_created",
                event_timestamp=plant.created_at,
                title=f"Plant registered: {plant.name}",
                description=f"Plant profile registered in {plant.location or 'unspecified location'}.",
            )
        )

        # 2. Manual Gallery Uploads
        gallery_images = self.db.scalars(
            select(PlantImage).where(
                PlantImage.plant_id == plant_id, PlantImage.source_type == "manual_upload"
            )
        ).all()
        for img in gallery_images:
            events.append(
                TimelineEventResponse(
                    event_id=f"gallery-{img.id}",
                    event_type="gallery_image_added",
                    event_timestamp=img.created_at,
                    title="Gallery photo added",
                    description="Manual progress photograph added to gallery.",
                    related_gallery_image_id=img.id,
                )
            )

        # 3. Analysis Scans
        scans = self.db.scalars(
            select(Analysis).where(Analysis.plant_id == plant_id, Analysis.user_id == user_id)
        ).all()
        for scan in scans:
            scan_time = scan.completed_at or scan.created_at
            if scan.status == "completed":
                summary = scan.result_data.get("plant_summary") or {} if scan.result_data else {}
                h_status = summary.get("health_status") or "analyzed"
                diag = summary.get("primary_diagnosis")
                raw_sev = summary.get("average_severity_percentage")
                sev = round(float(raw_sev), 1) if raw_sev is not None and isinstance(raw_sev, (int, float)) else None

                events.append(
                    TimelineEventResponse(
                        event_id=f"scan-{scan.id}",
                        event_type="scan_completed",
                        event_timestamp=scan_time,
                        title=f"Scan completed: {h_status.replace('_', ' ').capitalize()}",
                        description=f"Analysis completed. Diagnosis: {diag or 'Healthy / No disease detected'}.",
                        related_analysis_id=scan.id,
                        metrics={
                            "health_status": h_status,
                            "primary_diagnosis": diag,
                            "severity_percentage": sev,
                        },
                    )
                )

                if (
                    h_status in ("mildly_diseased", "severely_diseased")
                    and diag
                    and diag.lower() != "healthy"
                ):
                    events.append(
                        TimelineEventResponse(
                            event_id=f"disease-{scan.id}",
                            event_type="disease_detected",
                            event_timestamp=scan_time,
                            title=f"Disease detected: {diag}",
                            description=f"Identified {diag} with average measured severity {f'{sev}%' if sev is not None else 'N/A'}.",
                            related_analysis_id=scan.id,
                            metrics={
                                "disease": diag,
                                "severity_percentage": sev,
                                "health_status": h_status,
                            },
                        )
                    )
            elif scan.status == "failed":
                failure_msg = (
                    scan.failure_data.get("message")
                    if scan.failure_data
                    else "Scan execution encountered a failure."
                )
                events.append(
                    TimelineEventResponse(
                        event_id=f"scan-{scan.id}",
                        event_type="scan_failed",
                        event_timestamp=scan_time,
                        title="Scan failed",
                        description=failure_msg,
                        related_analysis_id=scan.id,
                    )
                )

        # Sort events chronologically, newest first
        events.sort(key=lambda e: e.event_timestamp, reverse=True)

        total = len(events)
        paged_events = events[offset : offset + limit]
        has_more = (offset + len(paged_events)) < total

        return PaginatedTimelineResponse(
            items=paged_events,
            total=total,
            limit=limit,
            offset=offset,
            has_more=has_more,
        )

    def get_plant_severity_progression(
        self, plant_id: UUID, user_id: UUID
    ) -> PlantSeverityProgressionResponse:
        """Retrieve historical mask-derived severity observations for an owned plant."""
        self._get_owned_plant_entity(plant_id, user_id)

        scans = self.db.scalars(
            select(Analysis)
            .where(Analysis.plant_id == plant_id, Analysis.user_id == user_id)
            .order_by(Analysis.created_at.asc(), Analysis.id.asc())
        ).all()

        observations: List[PlantSeverityObservation] = []
        usable_count = 0

        for scan in scans:
            sev_val = None
            is_usable = False
            h_status = None
            assessment = None

            if scan.status == "completed" and scan.result_data:
                summary = scan.result_data.get("plant_summary") or {}
                h_status = summary.get("health_status")
                raw_sev = summary.get("average_severity_percentage")
                if raw_sev is not None and isinstance(raw_sev, (int, float)):
                    sev_val = round(float(raw_sev), 2)
                    is_usable = True
                    usable_count += 1
                assessment = summary.get("primary_diagnosis")

            observations.append(
                PlantSeverityObservation(
                    analysis_id=scan.id,
                    timestamp=scan.created_at,
                    severity_percentage=sev_val,
                    is_usable=is_usable,
                    health_status=h_status,
                    assessment=assessment,
                )
            )

        return PlantSeverityProgressionResponse(
            plant_id=plant_id,
            observations=observations,
            total_observations=len(observations),
            usable_observations=usable_count,
        )

    def get_plant_disease_history(
        self, plant_id: UUID, user_id: UUID
    ) -> PlantDiseaseHistoryResponse:
        """Retrieve historical model-predicted disease diagnoses and detection frequency."""
        self._get_owned_plant_entity(plant_id, user_id)

        scans = self.db.scalars(
            select(Analysis)
            .where(
                Analysis.plant_id == plant_id,
                Analysis.user_id == user_id,
                Analysis.status == "completed",
            )
            .order_by(Analysis.created_at.asc(), Analysis.id.asc())
        ).all()

        seen_diseases: set[str] = set()
        detected_counts: dict[str, int] = {}
        records: List[PlantDiseaseRecord] = []

        for scan in scans:
            if not scan.result_data:
                continue

            summary = scan.result_data.get("plant_summary") or {}
            primary = summary.get("primary_diagnosis")
            breakdown = summary.get("disease_breakdown") or {}

            # Collect unique non-healthy disease names identified in this scan
            diseases_to_log: list[str] = []
            if primary and primary.lower() != "healthy":
                diseases_to_log.append(primary)
            for d in breakdown.keys():
                if d.lower() != "healthy" and d not in diseases_to_log:
                    diseases_to_log.append(d)

            if not diseases_to_log:
                continue

            raw_sev = summary.get("average_severity_percentage")
            sev = round(float(raw_sev), 2) if raw_sev is not None and isinstance(raw_sev, (int, float)) else None

            # Check confidence and OOD from leaves
            leaves = scan.result_data.get("leaves") or []
            leaf_conf = None
            is_ood = False
            for leaf in leaves:
                cls_data = leaf.get("classification") or {}
                if cls_data and "confidence" in cls_data and cls_data["confidence"] is not None:
                    leaf_conf = round(float(cls_data["confidence"]), 4)
                ood_data = leaf.get("ood") or {}
                if ood_data.get("is_ood") or ood_data.get("status") == "ood_detected":
                    is_ood = True

            for disease in diseases_to_log:
                is_first = disease not in seen_diseases
                seen_diseases.add(disease)
                detected_counts[disease] = detected_counts.get(disease, 0) + 1

                records.append(
                    PlantDiseaseRecord(
                        analysis_id=scan.id,
                        timestamp=scan.created_at,
                        disease_name=disease,
                        confidence=leaf_conf,
                        severity_percentage=sev,
                        is_first_detection=is_first,
                        is_ood=is_ood,
                        is_model_prediction=True,
                    )
                )

        return PlantDiseaseHistoryResponse(
            plant_id=plant_id,
            records=records,
            detected_diseases_summary=detected_counts,
        )

    def get_plant_analytics(
        self, plant_id: UUID, user_id: UUID
    ) -> PlantAnalyticsResponse:
        """Retrieve aggregated analytical health metrics and severity comparisons for an owned plant."""
        self._get_owned_plant_entity(plant_id, user_id)

        scans = self.db.scalars(
            select(Analysis)
            .where(Analysis.plant_id == plant_id, Analysis.user_id == user_id)
            .order_by(Analysis.created_at.desc(), Analysis.id.desc())
        ).all()

        total_scans = len(scans)
        successful_scans = sum(1 for s in scans if s.status == "completed")
        failed_scans = sum(1 for s in scans if s.status == "failed")
        partial_scans = sum(
            1
            for s in scans
            if s.status == "completed"
            and s.result_data
            and (
                s.result_data.get("partial_failures")
                or (s.result_data.get("plant_summary") or {}).get("health_status") == "unknown"
            )
        )

        gallery_count = self.db.scalar(
            select(func.count(PlantImage.id)).where(PlantImage.plant_id == plant_id)
        ) or 0

        # Calculate severity difference between latest two usable severity observations
        usable_severities: list[float] = []
        latest_disease: Optional[str] = None
        disease_frequencies: dict[str, int] = {}

        for s in scans:
            if s.status == "completed" and s.result_data:
                summary = s.result_data.get("plant_summary") or {}
                raw_sev = summary.get("average_severity_percentage")
                if raw_sev is not None and isinstance(raw_sev, (int, float)):
                    usable_severities.append(float(raw_sev))

                diag = summary.get("primary_diagnosis")
                if diag and not latest_disease:
                    latest_disease = diag

                breakdown = summary.get("disease_breakdown") or {}
                for d, count in breakdown.items():
                    if d.lower() != "healthy":
                        disease_frequencies[d] = disease_frequencies.get(d, 0) + count

        latest_sev = round(usable_severities[0], 2) if len(usable_severities) >= 1 else None
        prev_sev = round(usable_severities[1], 2) if len(usable_severities) >= 2 else None

        sev_diff = None
        sev_interp = None
        if latest_sev is not None and prev_sev is not None:
            sev_diff = round(latest_sev - prev_sev, 2)
            if sev_diff > 0.05:
                sev_interp = "increased"
            elif sev_diff < -0.05:
                sev_interp = "decreased"
            else:
                sev_interp = "unchanged"

        most_freq = (
            max(disease_frequencies.items(), key=lambda item: item[1])[0]
            if disease_frequencies
            else None
        )

        latest_scan_time = scans[0].created_at if scans else None

        return PlantAnalyticsResponse(
            plant_id=plant_id,
            total_scans=total_scans,
            successful_scans=successful_scans,
            failed_scans=failed_scans,
            partial_scans=partial_scans,
            latest_scan_timestamp=latest_scan_time,
            latest_disease_prediction=latest_disease,
            latest_severity_percentage=latest_sev,
            previous_severity_percentage=prev_sev,
            severity_difference=sev_diff,
            severity_interpretation=sev_interp,
            most_frequent_disease=most_freq,
            gallery_image_count=gallery_count,
        )

    def compare_scans(
        self, plant_id: UUID, user_id: UUID, analysis_id_a: UUID, analysis_id_b: UUID
    ) -> ScanComparisonResponse:
        """Compare two scans belonging to the specified plant, evaluating changes in diagnosis and severity."""
        self._get_owned_plant_entity(plant_id, user_id)

        analysis_a = self.db.scalar(
            select(Analysis).where(Analysis.id == analysis_id_a, Analysis.user_id == user_id)
        )
        analysis_b = self.db.scalar(
            select(Analysis).where(Analysis.id == analysis_id_b, Analysis.user_id == user_id)
        )

        if analysis_a is None or analysis_b is None:
            missing_id = analysis_id_a if analysis_a is None else analysis_id_b
            raise AnalysisScanNotFoundError(f"Analysis scan {missing_id} not found or not owned by user")

        if analysis_a.plant_id != plant_id or analysis_b.plant_id != plant_id:
            raise IncompatibleScanComparisonError(
                f"Both scans ({analysis_id_a}, {analysis_id_b}) must be associated with plant {plant_id}"
            )

        # Chronological ordering: earlier first, later second
        if analysis_a.created_at <= analysis_b.created_at:
            earlier_scan, later_scan = analysis_a, analysis_b
        else:
            earlier_scan, later_scan = analysis_b, analysis_a

        earlier_summary = self._extract_scan_summary(earlier_scan)
        later_summary = self._extract_scan_summary(later_scan)

        earlier_detail = ScanComparisonDetail(
            analysis_id=earlier_summary.analysis_id,
            timestamp=earlier_summary.created_at,
            status=earlier_summary.status,
            primary_diagnosis=earlier_summary.primary_diagnosis,
            confidence=earlier_summary.confidence,
            severity_percentage=earlier_summary.severity_percentage,
            is_ood=bool(earlier_summary.is_ood),
            health_status=earlier_summary.health_status,
            image_url=earlier_summary.image_url,
        )

        later_detail = ScanComparisonDetail(
            analysis_id=later_summary.analysis_id,
            timestamp=later_summary.created_at,
            status=later_summary.status,
            primary_diagnosis=later_summary.primary_diagnosis,
            confidence=later_summary.confidence,
            severity_percentage=later_summary.severity_percentage,
            is_ood=bool(later_summary.is_ood),
            health_status=later_summary.health_status,
            image_url=later_summary.image_url,
        )

        sev_diff = None
        if (
            later_detail.severity_percentage is not None
            and earlier_detail.severity_percentage is not None
        ):
            sev_diff = round(later_detail.severity_percentage - earlier_detail.severity_percentage, 2)

        conf_diff = None
        if later_detail.confidence is not None and earlier_detail.confidence is not None:
            conf_diff = round(later_detail.confidence - earlier_detail.confidence, 4)

        disease_changed = earlier_detail.primary_diagnosis != later_detail.primary_diagnosis
        status_changed = (
            earlier_detail.status != later_detail.status
            or earlier_detail.health_status != later_detail.health_status
        )

        if disease_changed:
            summary = (
                f"Diagnosis changed from {earlier_detail.primary_diagnosis or 'none'} "
                f"to {later_detail.primary_diagnosis or 'none'}."
            )
        elif sev_diff is not None:
            direction = "increased" if sev_diff > 0 else ("decreased" if sev_diff < 0 else "remained steady")
            summary = (
                f"Diagnosis remained {later_detail.primary_diagnosis or 'consistent'}; "
                f"affected area severity {direction} by {abs(sev_diff)}%."
            )
        else:
            summary = f"Comparison between scan from {earlier_detail.timestamp.date()} and {later_detail.timestamp.date()}."

        comparison_notes = (
            "Comparisons reflect mask-based lesion segmentation at specific capture points. "
            "Variations in lighting, leaf angle, camera distance, and segmentation boundaries "
            "may influence numeric differentials."
        )

        return ScanComparisonResponse(
            plant_id=plant_id,
            earlier_scan=earlier_detail,
            later_scan=later_detail,
            severity_difference=sev_diff,
            confidence_difference=conf_diff,
            disease_changed=disease_changed,
            status_changed=status_changed,
            summary=summary,
            comparison_notes=comparison_notes,
        )


def get_plant_management_service(
    db: Annotated[Session, Depends(get_db)]
) -> PlantManagementService:
    """FastAPI dependency for injecting the PlantManagementService."""
    try:
        storage = create_object_storage()
    except StorageConfigurationError:
        storage = None
    return ApplicationPlantManagementService(db=db, storage=storage)
