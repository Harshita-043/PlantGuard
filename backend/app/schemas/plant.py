"""Schemas for plant entity and plant tracking workflows."""
from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.analysis_lifecycle import AnalysisLifecycleResponse


class PlantCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(..., min_length=1, max_length=128, description="User-assigned plant name")
    species: Optional[str] = Field(None, max_length=128, description="Botanical or common species name")
    location: Optional[str] = Field(None, max_length=128, description="Garden, pot, or greenhouse location")
    notes: Optional[str] = Field(None, max_length=512, description="Agronomic or care notes")


class PlantUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: Optional[str] = Field(None, min_length=1, max_length=128)
    species: Optional[str] = Field(None, max_length=128)
    location: Optional[str] = Field(None, max_length=128)
    notes: Optional[str] = Field(None, max_length=512)


class PlantResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: UUID
    name: str
    species: Optional[str] = None
    location: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    total_scans: int = 0
    health_status: Optional[str] = None
    latest_analysis: Optional[AnalysisLifecycleResponse] = None
    image_object_key: Optional[str] = None
    image_url: Optional[str] = None
    thumbnail_object_key: Optional[str] = None
    thumbnail_url: Optional[str] = None


class PlantDetailResponse(PlantResponse):
    recent_scans: List[AnalysisLifecycleResponse] = Field(default_factory=list)
    health_trend: List[Dict[str, Any]] = Field(default_factory=list)


class PaginatedPlantResponse(BaseModel):
    items: List[PlantResponse] = Field(default_factory=list)
    total: int = Field(..., ge=0, description="Total number of plants owned by the user")
    limit: int = Field(..., ge=1, le=100, description="Page limit applied")
    offset: int = Field(..., ge=0, description="Page offset applied")
    has_more: bool = Field(..., description="Whether more items exist beyond this page")


class PlantImageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    plant_id: UUID
    original_object_key: str
    thumbnail_object_key: Optional[str] = None
    original_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    source_type: str
    analysis_id: Optional[UUID] = None
    created_at: datetime
    image_metadata: Optional[Dict[str, Any]] = None


class PaginatedPlantImageResponse(BaseModel):
    items: List[PlantImageResponse] = Field(default_factory=list)
    total: int = Field(..., ge=0, description="Total images in gallery")
    limit: int = Field(..., ge=1, le=100, description="Page limit applied")
    offset: int = Field(..., ge=0, description="Page offset applied")
    has_more: bool = Field(..., description="Whether more images exist beyond this page")


class ScanToAvatarRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    analysis_id: UUID
    asset_key: Optional[str] = None


# --- V4 Plant Health Timeline & Analytics Schemas ---

class PlantScanSummaryResponse(BaseModel):
    """Compact summary of a scan associated with a plant."""
    model_config = ConfigDict(from_attributes=True)

    analysis_id: UUID
    plant_id: UUID
    created_at: datetime
    completed_at: Optional[datetime] = None
    status: str
    processing_time_ms: Optional[int] = None
    primary_diagnosis: Optional[str] = None
    confidence: Optional[float] = None
    severity_percentage: Optional[float] = None
    is_ood: Optional[bool] = None
    health_status: Optional[str] = None
    image_object_key: Optional[str] = None
    image_url: Optional[str] = None


class PaginatedPlantScanHistoryResponse(BaseModel):
    """Paginated list of scans associated with a plant."""
    items: List[PlantScanSummaryResponse] = Field(default_factory=list)
    total: int = Field(..., ge=0)
    limit: int = Field(..., ge=1, le=100)
    offset: int = Field(..., ge=0)
    has_more: bool


class TimelineEventResponse(BaseModel):
    """Chronological event representing a milestone or change in plant health."""
    event_id: str
    event_type: str = Field(..., description="plant_created, gallery_image_added, scan_completed, scan_failed, disease_detected")
    event_timestamp: datetime
    title: str
    description: str
    related_analysis_id: Optional[UUID] = None
    related_gallery_image_id: Optional[UUID] = None
    metrics: Optional[Dict[str, Any]] = None


class PaginatedTimelineResponse(BaseModel):
    """Paginated chronological timeline of plant events."""
    items: List[TimelineEventResponse] = Field(default_factory=list)
    total: int = Field(..., ge=0)
    limit: int = Field(..., ge=1, le=100)
    offset: int = Field(..., ge=0)
    has_more: bool


class PlantSeverityObservation(BaseModel):
    """Quantitative mask-based severity observation from an analysis scan."""
    analysis_id: UUID
    timestamp: datetime
    severity_percentage: Optional[float] = None
    is_usable: bool = Field(..., description="True if valid mask-derived severity was recorded")
    health_status: Optional[str] = None
    assessment: Optional[str] = None


class PlantSeverityProgressionResponse(BaseModel):
    """Historical progression of mask-based severity observations for a plant."""
    plant_id: UUID
    observations: List[PlantSeverityObservation] = Field(default_factory=list)
    total_observations: int
    usable_observations: int


class PlantDiseaseRecord(BaseModel):
    """Historical disease diagnosis record for a plant."""
    analysis_id: UUID
    timestamp: datetime
    disease_name: str
    confidence: Optional[float] = None
    severity_percentage: Optional[float] = None
    is_first_detection: bool
    is_ood: bool = False
    is_model_prediction: bool = True


class PlantDiseaseHistoryResponse(BaseModel):
    """Disease detection history and frequency summary for a plant."""
    plant_id: UUID
    records: List[PlantDiseaseRecord] = Field(default_factory=list)
    detected_diseases_summary: Dict[str, int] = Field(default_factory=dict)
    caveat: str = "Disease diagnoses are model-generated predictions and require visual or agronomic confirmation."


class PlantAnalyticsResponse(BaseModel):
    """Aggregated analytical health metrics for a plant profile."""
    plant_id: UUID
    total_scans: int
    successful_scans: int
    failed_scans: int
    partial_scans: int
    latest_scan_timestamp: Optional[datetime] = None
    latest_disease_prediction: Optional[str] = None
    latest_severity_percentage: Optional[float] = None
    previous_severity_percentage: Optional[float] = None
    severity_difference: Optional[float] = None
    severity_interpretation: Optional[str] = None
    most_frequent_disease: Optional[str] = None
    gallery_image_count: int
    analytics_caveat: str = (
        "Image conditions, camera distance, leaf selection, and segmentation boundaries "
        "affect comparative measurements."
    )


class ScanComparisonDetail(BaseModel):
    """Scan details formatted for comparative analysis."""
    analysis_id: UUID
    timestamp: datetime
    status: str
    primary_diagnosis: Optional[str] = None
    confidence: Optional[float] = None
    severity_percentage: Optional[float] = None
    is_ood: bool = False
    health_status: Optional[str] = None
    image_url: Optional[str] = None


class ScanComparisonResponse(BaseModel):
    """Comparative analysis of two scans belonging to the same plant."""
    plant_id: UUID
    earlier_scan: ScanComparisonDetail
    later_scan: ScanComparisonDetail
    severity_difference: Optional[float] = None
    confidence_difference: Optional[float] = None
    disease_changed: bool
    status_changed: bool
    summary: str
    comparison_notes: str




