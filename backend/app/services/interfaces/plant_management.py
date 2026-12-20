"""Plant Management Service Interface.

Defines the contract for managing user plant profiles, associated scan summaries,
paginated listings, plant avatar images with thumbnails, plant image galleries,
and scan-to-avatar conversions.
"""
from abc import ABC, abstractmethod
from typing import Optional, Tuple
from uuid import UUID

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
)


class PlantServiceError(Exception):
    """Base exception for plant service operations."""
    pass


class PlantNotFoundError(PlantServiceError):
    """Raised when a plant cannot be found or is not owned by the requesting user."""
    pass


class AnalysisScanNotFoundError(PlantServiceError):
    """Raised when an analysis record cannot be found or is not owned by the requesting user."""
    pass


class ScanNotAssociatedWithPlantError(PlantServiceError):
    """Raised when attempting to disassociate a scan that is not linked to the specified plant."""
    pass


class PlantAvatarNotFoundError(PlantServiceError):
    """Raised when a plant does not have an avatar image associated."""
    pass


class PlantImageNotFoundError(PlantServiceError):
    """Raised when a plant gallery image cannot be found or does not belong to the plant."""
    pass


class ImageDeleteForbiddenError(PlantServiceError):
    """Raised when attempting to delete a gallery image that is tied to an analysis or active scan."""
    pass


class InvalidScanAssetError(PlantServiceError):
    """Raised when an asset requested for scan-to-avatar does not belong to the analysis or is invalid."""
    pass


class IncompatibleScanComparisonError(PlantServiceError):
    """Raised when two scans cannot be compared because one or both do not belong to the plant."""
    pass


class InvalidPaginationError(PlantServiceError):
    """Raised when pagination parameters are out of valid bounds."""
    pass


class PlantManagementService(ABC):
    """Application-facing interface for plant profile and image gallery management."""

    @abstractmethod
    def create_plant(self, user_id: UUID, payload: PlantCreate) -> PlantResponse:
        """Create a new plant profile owned by the specified user."""
        pass

    @abstractmethod
    def get_plant(self, plant_id: UUID, user_id: UUID) -> PlantResponse:
        """Retrieve a plant profile owned by the specified user."""
        pass

    @abstractmethod
    def get_plant_detail(self, plant_id: UUID, user_id: UUID) -> PlantDetailResponse:
        """Retrieve detailed plant profile including scan history and health trend."""
        pass

    @abstractmethod
    def list_user_plants(
        self, user_id: UUID, limit: int = 20, offset: int = 0
    ) -> PaginatedPlantResponse:
        """List plant profiles belonging to the specified user with database-level pagination."""
        pass

    @abstractmethod
    def update_plant(self, plant_id: UUID, user_id: UUID, payload: PlantUpdate) -> PlantResponse:
        """Update fields on an owned plant profile."""
        pass

    @abstractmethod
    def delete_plant(self, plant_id: UUID, user_id: UUID) -> None:
        """Delete an owned plant profile, safely preserving analysis records."""
        pass

    @abstractmethod
    def associate_scan(self, plant_id: UUID, analysis_id: UUID, user_id: UUID) -> AnalysisLifecycleResponse:
        """Associate an owned analysis scan with an owned plant profile."""
        pass

    @abstractmethod
    def disassociate_scan(self, plant_id: UUID, analysis_id: UUID, user_id: UUID) -> AnalysisLifecycleResponse:
        """Disassociate an analysis scan from a plant profile."""
        pass

    @abstractmethod
    def upload_avatar(
        self, plant_id: UUID, user_id: UUID, image_bytes: bytes, content_type: str
    ) -> PlantResponse:
        """Upload and assign a primary avatar image and generated thumbnail for an owned plant."""
        pass

    @abstractmethod
    def remove_avatar(self, plant_id: UUID, user_id: UUID) -> PlantResponse:
        """Remove and clean up the primary avatar image and thumbnail for an owned plant."""
        pass

    @abstractmethod
    def get_avatar_asset(self, plant_id: UUID, user_id: UUID) -> Tuple[bytes, str]:
        """Retrieve raw original avatar bytes and content type for an owned plant."""
        pass

    @abstractmethod
    def get_avatar_thumbnail_asset(self, plant_id: UUID, user_id: UUID) -> Tuple[bytes, str]:
        """Retrieve raw thumbnail avatar bytes and content type for an owned plant."""
        pass

    @abstractmethod
    def upload_gallery_image(
        self,
        plant_id: UUID,
        user_id: UUID,
        image_bytes: bytes,
        content_type: str,
        metadata: Optional[dict] = None,
    ) -> PlantImageResponse:
        """Upload a progress image to the plant gallery with an auto-generated thumbnail."""
        pass

    @abstractmethod
    def list_gallery_images(
        self, plant_id: UUID, user_id: UUID, limit: int = 20, offset: int = 0
    ) -> PaginatedPlantImageResponse:
        """List historical gallery images for an owned plant, ordered chronologically newest first."""
        pass

    @abstractmethod
    def delete_gallery_image(self, plant_id: UUID, image_id: UUID, user_id: UUID) -> None:
        """Delete a manual gallery image, preventing accidental deletion of analysis scans."""
        pass

    @abstractmethod
    def get_gallery_image_asset(
        self, plant_id: UUID, image_id: UUID, user_id: UUID, kind: str = "original"
    ) -> Tuple[bytes, str]:
        """Retrieve raw bytes and content type for a gallery image ('original' or 'thumbnail')."""
        pass

    @abstractmethod
    def scan_to_avatar(
        self,
        plant_id: UUID,
        analysis_id: UUID,
        user_id: UUID,
        asset_key: Optional[str] = None,
    ) -> PlantResponse:
        """Assign an existing owned scan asset to be the plant's avatar with thumbnail generation."""
        pass

    @abstractmethod
    def get_plant_scan_history(
        self,
        plant_id: UUID,
        user_id: UUID,
        limit: int = 20,
        offset: int = 0,
        status_filter: Optional[str] = None,
    ) -> PaginatedPlantScanHistoryResponse:
        """Retrieve paginated scan history for an owned plant, ordered newest first."""
        pass

    @abstractmethod
    def get_plant_timeline(
        self, plant_id: UUID, user_id: UUID, limit: int = 50, offset: int = 0
    ) -> PaginatedTimelineResponse:
        """Retrieve a chronological timeline of persisted plant events (registration, scans, gallery)."""
        pass

    @abstractmethod
    def get_plant_severity_progression(
        self, plant_id: UUID, user_id: UUID
    ) -> PlantSeverityProgressionResponse:
        """Retrieve historical mask-derived severity observations for an owned plant."""
        pass

    @abstractmethod
    def get_plant_disease_history(
        self, plant_id: UUID, user_id: UUID
    ) -> PlantDiseaseHistoryResponse:
        """Retrieve historical model-predicted disease diagnoses and detection frequency."""
        pass

    @abstractmethod
    def get_plant_analytics(
        self, plant_id: UUID, user_id: UUID
    ) -> PlantAnalyticsResponse:
        """Retrieve aggregated analytical health metrics and severity comparisons for an owned plant."""
        pass

    @abstractmethod
    def compare_scans(
        self, plant_id: UUID, user_id: UUID, analysis_id_a: UUID, analysis_id_b: UUID
    ) -> ScanComparisonResponse:
        """Compare two scans belonging to the specified plant, evaluating changes in diagnosis and severity."""
        pass

