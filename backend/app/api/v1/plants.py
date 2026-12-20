"""Authenticated plant management endpoints (V1, V2, and V3)."""
import logging
from typing import Annotated, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status

from app.api.v1.analyze import _read_validated_image
from app.api.v1.auth import get_current_user
from app.models.user import User
from app.schemas.analysis_lifecycle import AnalysisLifecycleResponse
from app.schemas.plant import (
    PaginatedPlantImageResponse,
    PaginatedPlantResponse,
    PaginatedPlantScanHistoryResponse,
    PaginatedTimelineResponse,
    PlantAnalyticsResponse,
    PlantCreate,
    PlantDetailResponse,
    PlantDiseaseHistoryResponse,
    PlantImageResponse,
    PlantResponse,
    PlantSeverityProgressionResponse,
    PlantUpdate,
    ScanComparisonResponse,
    ScanToAvatarRequest,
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
from app.services.plant_management_service import get_plant_management_service
from app.storage import StorageConfigurationError, StorageError

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("", response_model=PlantResponse, status_code=status.HTTP_201_CREATED)
def create_plant(
    payload: PlantCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> PlantResponse:
    """Register a new plant belonging to the authenticated user."""
    return service.create_plant(user_id=current_user.id, payload=payload)


@router.get("", response_model=PaginatedPlantResponse)
def list_plants(
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedPlantResponse:
    """List all plants owned by the authenticated user with database-level pagination."""
    try:
        return service.list_user_plants(user_id=current_user.id, limit=limit, offset=offset)
    except InvalidPaginationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.get("/{plant_id}", response_model=PlantDetailResponse)
def get_plant_detail(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> PlantDetailResponse:
    """Retrieve details, scan history, and health trend for an owned plant."""
    try:
        return service.get_plant_detail(plant_id=plant_id, user_id=current_user.id)
    except PlantNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Plant not found",
        )


@router.patch("/{plant_id}", response_model=PlantResponse)
def update_plant(
    plant_id: UUID,
    payload: PlantUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> PlantResponse:
    """Update metadata for an owned plant."""
    try:
        return service.update_plant(plant_id=plant_id, user_id=current_user.id, payload=payload)
    except PlantNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Plant not found",
        )


@router.delete("/{plant_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_plant(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> None:
    """Delete an owned plant. Associated scans will remain with plant_id set to null."""
    try:
        service.delete_plant(plant_id=plant_id, user_id=current_user.id)
    except PlantNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Plant not found",
        )


@router.post("/{plant_id}/scans/{analysis_id}", response_model=AnalysisLifecycleResponse)
def associate_scan_with_plant(
    plant_id: UUID,
    analysis_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> AnalysisLifecycleResponse:
    """Link an owned analysis scan to an owned plant."""
    try:
        return service.associate_scan(
            plant_id=plant_id, analysis_id=analysis_id, user_id=current_user.id
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except AnalysisScanNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found")


@router.delete("/{plant_id}/scans/{analysis_id}", response_model=AnalysisLifecycleResponse)
def disassociate_scan_from_plant(
    plant_id: UUID,
    analysis_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> AnalysisLifecycleResponse:
    """Unlink an analysis scan from a plant."""
    try:
        return service.disassociate_scan(
            plant_id=plant_id, analysis_id=analysis_id, user_id=current_user.id
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except (AnalysisScanNotFoundError, ScanNotAssociatedWithPlantError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Analysis not found on this plant",
        )


# =========================================================================
# Plant Avatar Endpoints (V2 / V3 with automatic thumbnails)
# =========================================================================

@router.post("/{plant_id}/image", response_model=PlantResponse)
async def upload_plant_image(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
    file: UploadFile = File(...),
) -> PlantResponse:
    """Upload and set the primary avatar image and auto-generate thumbnail for an owned plant."""
    try:
        image_content, content_type = await _read_validated_image(file)
    finally:
        await file.close()

    try:
        return service.upload_avatar(
            plant_id=plant_id,
            user_id=current_user.id,
            image_bytes=image_content,
            content_type=content_type,
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except (StorageConfigurationError, StorageError) as exc:
        logger.error("Avatar storage failed for plant %s: %s", plant_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Image storage is unavailable",
        ) from exc


@router.get("/{plant_id}/image")
def get_plant_image(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> Response:
    """Retrieve raw avatar image content for an owned plant."""
    try:
        content, content_type = service.get_avatar_asset(plant_id=plant_id, user_id=current_user.id)
        return Response(content=content, media_type=content_type)
    except (PlantNotFoundError, PlantAvatarNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found")
    except (StorageConfigurationError, StorageError) as exc:
        logger.error("Avatar retrieval failed for plant %s: %s", plant_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Image storage is unavailable",
        ) from exc


@router.get("/{plant_id}/thumbnail")
def get_plant_avatar_thumbnail(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> Response:
    """Retrieve raw 128x128 avatar thumbnail content for an owned plant."""
    try:
        content, content_type = service.get_avatar_thumbnail_asset(plant_id=plant_id, user_id=current_user.id)
        return Response(content=content, media_type=content_type)
    except (PlantNotFoundError, PlantAvatarNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Thumbnail not found")
    except (StorageConfigurationError, StorageError) as exc:
        logger.error("Thumbnail retrieval failed for plant %s: %s", plant_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Image storage is unavailable",
        ) from exc


@router.delete("/{plant_id}/image", status_code=status.HTTP_204_NO_CONTENT)
def remove_plant_image(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> None:
    """Remove and clean up the avatar image and thumbnail for an owned plant."""
    try:
        service.remove_avatar(plant_id=plant_id, user_id=current_user.id)
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except (StorageConfigurationError, StorageError) as exc:
        logger.error("Avatar deletion failed for plant %s: %s", plant_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Image storage is unavailable",
        ) from exc


# =========================================================================
# V3 Feature B: Plant Image Gallery Endpoints
# =========================================================================

@router.post("/{plant_id}/gallery", response_model=PlantImageResponse, status_code=status.HTTP_201_CREATED)
async def upload_gallery_image(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
    file: UploadFile = File(...),
) -> PlantImageResponse:
    """Upload a manual progress image to the plant gallery with an auto-generated thumbnail."""
    try:
        image_content, content_type = await _read_validated_image(file)
    finally:
        await file.close()

    try:
        return service.upload_gallery_image(
            plant_id=plant_id,
            user_id=current_user.id,
            image_bytes=image_content,
            content_type=content_type,
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except (StorageConfigurationError, StorageError) as exc:
        logger.error("Gallery upload failed for plant %s: %s", plant_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Image storage is unavailable",
        ) from exc


@router.get("/{plant_id}/gallery", response_model=PaginatedPlantImageResponse)
def list_gallery_images(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedPlantImageResponse:
    """Retrieve chronological historical images from the plant gallery."""
    try:
        return service.list_gallery_images(
            plant_id=plant_id, user_id=current_user.id, limit=limit, offset=offset
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except InvalidPaginationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.delete("/{plant_id}/gallery/{image_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_gallery_image(
    plant_id: UUID,
    image_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> None:
    """Delete a manual gallery image from a plant's gallery."""
    try:
        service.delete_gallery_image(plant_id=plant_id, image_id=image_id, user_id=current_user.id)
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except PlantImageNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gallery image not found")
    except ImageDeleteForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except (StorageConfigurationError, StorageError) as exc:
        logger.error("Gallery deletion storage failure: %s", exc)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Image storage unavailable") from exc


@router.get("/{plant_id}/gallery/{image_id}/original")
def get_gallery_image_original(
    plant_id: UUID,
    image_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> Response:
    """Stream raw original binary image for a gallery item."""
    try:
        content, content_type = service.get_gallery_image_asset(
            plant_id=plant_id, image_id=image_id, user_id=current_user.id, kind="original"
        )
        return Response(content=content, media_type=content_type)
    except (PlantNotFoundError, PlantImageNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gallery image not found")


@router.get("/{plant_id}/gallery/{image_id}/thumbnail")
def get_gallery_image_thumbnail(
    plant_id: UUID,
    image_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> Response:
    """Stream raw 128x128 thumbnail binary image for a gallery item."""
    try:
        content, content_type = service.get_gallery_image_asset(
            plant_id=plant_id, image_id=image_id, user_id=current_user.id, kind="thumbnail"
        )
        return Response(content=content, media_type=content_type)
    except (PlantNotFoundError, PlantImageNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gallery thumbnail not found")


# =========================================================================
# V3 Feature C: Scan-to-Avatar Endpoints
# =========================================================================

@router.post("/{plant_id}/avatar/from-scan", response_model=PlantResponse)
def scan_to_avatar(
    plant_id: UUID,
    payload: ScanToAvatarRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> PlantResponse:
    """Assign an existing owned scan image asset to be the plant's avatar with thumbnail generation."""
    try:
        return service.scan_to_avatar(
            plant_id=plant_id,
            analysis_id=payload.analysis_id,
            user_id=current_user.id,
            asset_key=payload.asset_key,
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except AnalysisScanNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found")
    except ScanNotAssociatedWithPlantError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except InvalidScanAssetError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (StorageConfigurationError, StorageError) as exc:
        logger.error("Scan-to-avatar storage failure: %s", exc)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Image storage unavailable") from exc


@router.post("/{plant_id}/avatar/scan/{analysis_id}", response_model=PlantResponse)
def scan_to_avatar_path(
    plant_id: UUID,
    analysis_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
    asset_key: Annotated[Optional[str], Query()] = None,
) -> PlantResponse:
    """Path-based alternative for scan-to-avatar assignment."""
    try:
        return service.scan_to_avatar(
            plant_id=plant_id,
            analysis_id=analysis_id,
            user_id=current_user.id,
            asset_key=asset_key,
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except AnalysisScanNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found")
    except ScanNotAssociatedWithPlantError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except InvalidScanAssetError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (StorageConfigurationError, StorageError) as exc:
        logger.error("Scan-to-avatar storage failure: %s", exc)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Image storage unavailable") from exc


# --- V4 Plant Health Timeline & Analytics Endpoints ---

@router.get("/{plant_id}/analyses", response_model=PaginatedPlantScanHistoryResponse)
def get_plant_analyses(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    status_filter: Annotated[Optional[str], Query(alias="status")] = None,
) -> PaginatedPlantScanHistoryResponse:
    """Retrieve historical scan records associated with a plant, ordered newest first."""
    try:
        return service.get_plant_scan_history(
            plant_id=plant_id,
            user_id=current_user.id,
            limit=limit,
            offset=offset,
            status_filter=status_filter,
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except InvalidPaginationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/{plant_id}/timeline", response_model=PaginatedTimelineResponse)
def get_plant_timeline(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedTimelineResponse:
    """Retrieve a chronological timeline of persisted plant events (registration, scans, gallery)."""
    try:
        return service.get_plant_timeline(
            plant_id=plant_id,
            user_id=current_user.id,
            limit=limit,
            offset=offset,
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except InvalidPaginationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/{plant_id}/health-history", response_model=PlantSeverityProgressionResponse)
def get_plant_health_history(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> PlantSeverityProgressionResponse:
    """Retrieve historical mask-derived severity observations for an owned plant."""
    try:
        return service.get_plant_severity_progression(
            plant_id=plant_id,
            user_id=current_user.id,
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")


@router.get("/{plant_id}/disease-history", response_model=PlantDiseaseHistoryResponse)
def get_plant_disease_history(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> PlantDiseaseHistoryResponse:
    """Retrieve historical model-predicted disease diagnoses and detection frequency."""
    try:
        return service.get_plant_disease_history(
            plant_id=plant_id,
            user_id=current_user.id,
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")


@router.get("/{plant_id}/analytics", response_model=PlantAnalyticsResponse)
def get_plant_analytics(
    plant_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> PlantAnalyticsResponse:
    """Retrieve aggregated analytical health metrics and comparative severity for an owned plant."""
    try:
        return service.get_plant_analytics(
            plant_id=plant_id,
            user_id=current_user.id,
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")


@router.get("/{plant_id}/compare", response_model=ScanComparisonResponse)
def compare_plant_scans(
    plant_id: UUID,
    analysis_a: Annotated[UUID, Query(description="UUID of first analysis scan to compare")],
    analysis_b: Annotated[UUID, Query(description="UUID of second analysis scan to compare")],
    current_user: Annotated[User, Depends(get_current_user)],
    service: Annotated[PlantManagementService, Depends(get_plant_management_service)],
) -> ScanComparisonResponse:
    """Compare two scans belonging to the specified plant, evaluating changes in diagnosis and severity."""
    try:
        return service.compare_scans(
            plant_id=plant_id,
            user_id=current_user.id,
            analysis_id_a=analysis_a,
            analysis_id_b=analysis_b,
        )
    except PlantNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plant not found")
    except AnalysisScanNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis scan not found")
    except IncompatibleScanComparisonError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

