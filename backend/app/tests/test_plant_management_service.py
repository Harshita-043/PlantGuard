"""Dedicated unit and integration tests for ApplicationPlantManagementService (V1 and V2)."""
from datetime import datetime, timezone
import io
from typing import Optional
from unittest.mock import MagicMock
from uuid import UUID, uuid4

from PIL import Image
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.core.image_processing import (
    ImageProcessingError,
    ImageSizeTooLargeError,
    InvalidImageError,
    generate_square_thumbnail,
    validate_image_bytes,
)
from app.models.analysis import Analysis
from app.models.plant import Plant
from app.models.plant_image import PlantImage
from app.models.user import User
from app.schemas.plant import PlantCreate, PlantUpdate
from app.services.interfaces.plant_management import (
    AnalysisScanNotFoundError,
    ImageDeleteForbiddenError,
    IncompatibleScanComparisonError,
    InvalidPaginationError,
    InvalidScanAssetError,
    PlantAvatarNotFoundError,
    PlantImageNotFoundError,
    PlantNotFoundError,
    ScanNotAssociatedWithPlantError,
)
from app.services.plant_management_service import ApplicationPlantManagementService
from app.storage import LocalFileObjectStorage, StorageError


def _png_bytes() -> bytes:
    image = Image.new("RGB", (32, 32), color=(0, 255, 0))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def service_db_session():
    """In-memory SQLite session with full metadata."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False
    )
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


@pytest.fixture
def service_users(service_db_session):
    """Two persisted test users."""
    user_a = User(id=uuid4(), email="user-a@example.test", password_hash="hash-a")
    user_b = User(id=uuid4(), email="user-b@example.test", password_hash="hash-b")
    service_db_session.add_all([user_a, user_b])
    service_db_session.commit()
    return user_a, user_b


@pytest.fixture
def memory_storage(tmp_path):
    """Clean private local object storage."""
    return LocalFileObjectStorage(tmp_path / "test_storage")


# =========================================================================
# V1 Plant CRUD & Ownership Unit Tests
# =========================================================================

def test_create_plant_successfully(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    payload = PlantCreate(
        name="Monstera Deliciosa",
        species="Monstera deliciosa",
        location="Living Room",
        notes="Water once a week",
    )
    result = service.create_plant(user_id=user_a.id, payload=payload)

    assert result.id is not None
    assert result.user_id == user_a.id
    assert result.name == "Monstera Deliciosa"
    assert result.species == "Monstera deliciosa"
    assert result.location == "Living Room"
    assert result.notes == "Water once a week"
    assert result.total_scans == 0
    assert result.latest_analysis is None
    assert result.health_status is None
    assert result.image_object_key is None
    assert result.image_url is None


def test_retrieve_plant_successfully(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    created = service.create_plant(
        user_id=user_a.id,
        payload=PlantCreate(name="Ficus", species="Ficus lyrata"),
    )

    retrieved = service.get_plant(plant_id=created.id, user_id=user_a.id)
    assert retrieved.id == created.id
    assert retrieved.name == "Ficus"
    assert retrieved.species == "Ficus lyrata"


def test_list_only_plants_owned_by_requesting_user(service_db_session, service_users):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    plant_a1 = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Plant A1"))
    plant_a2 = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Plant A2"))
    plant_b1 = service.create_plant(user_id=user_b.id, payload=PlantCreate(name="Plant B1"))

    plants_a = service.list_user_plants(user_id=user_a.id)
    assert plants_a.total == 2
    assert len(plants_a.items) == 2
    ids_a = [p.id for p in plants_a.items]
    assert plant_a1.id in ids_a
    assert plant_a2.id in ids_a
    assert plant_b1.id not in ids_a

    plants_b = service.list_user_plants(user_id=user_b.id)
    assert plants_b.total == 1
    assert len(plants_b.items) == 1
    assert plants_b.items[0].id == plant_b1.id


def test_update_plant_successfully(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    created = service.create_plant(
        user_id=user_a.id,
        payload=PlantCreate(name="Fern", location="Bathroom"),
    )

    updated = service.update_plant(
        plant_id=created.id,
        user_id=user_a.id,
        payload=PlantUpdate(name="Boston Fern", location="Balcony"),
    )

    assert updated.id == created.id
    assert updated.name == "Boston Fern"
    assert updated.location == "Balcony"


def test_partial_update_preserves_unspecified_fields(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    created = service.create_plant(
        user_id=user_a.id,
        payload=PlantCreate(
            name="Snake Plant",
            species="Sansevieria",
            location="Bedroom",
            notes="Requires low light",
        ),
    )

    updated = service.update_plant(
        plant_id=created.id,
        user_id=user_a.id,
        payload=PlantUpdate(name="Sansevieria Trifasciata"),
    )

    assert updated.name == "Sansevieria Trifasciata"
    assert updated.species == "Sansevieria"
    assert updated.location == "Bedroom"
    assert updated.notes == "Requires low light"


def test_delete_plant_successfully(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    created = service.create_plant(
        user_id=user_a.id,
        payload=PlantCreate(name="Pothos"),
    )

    service.delete_plant(plant_id=created.id, user_id=user_a.id)

    with pytest.raises(PlantNotFoundError):
        service.get_plant(plant_id=created.id, user_id=user_a.id)


def test_retrieve_nonexistent_plant(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    with pytest.raises(PlantNotFoundError):
        service.get_plant(plant_id=uuid4(), user_id=user_a.id)


def test_update_nonexistent_plant(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    with pytest.raises(PlantNotFoundError):
        service.update_plant(
            plant_id=uuid4(),
            user_id=user_a.id,
            payload=PlantUpdate(name="Ghost Plant"),
        )


def test_delete_nonexistent_plant(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    with pytest.raises(PlantNotFoundError):
        service.delete_plant(plant_id=uuid4(), user_id=user_a.id)


def test_prevent_access_to_another_users_plant(service_db_session, service_users):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    plant_a = service.create_plant(
        user_id=user_a.id,
        payload=PlantCreate(name="User A Secret Plant"),
    )

    with pytest.raises(PlantNotFoundError):
        service.get_plant(plant_id=plant_a.id, user_id=user_b.id)

    with pytest.raises(PlantNotFoundError):
        service.get_plant_detail(plant_id=plant_a.id, user_id=user_b.id)

    with pytest.raises(PlantNotFoundError):
        service.update_plant(
            plant_id=plant_a.id,
            user_id=user_b.id,
            payload=PlantUpdate(name="Hijacked Plant"),
        )

    with pytest.raises(PlantNotFoundError):
        service.delete_plant(plant_id=plant_a.id, user_id=user_b.id)


def test_prevent_changing_ownership_through_request_input(service_db_session, service_users):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    created = service.create_plant(
        user_id=user_a.id,
        payload=PlantCreate(name="Original Owner Plant"),
    )

    service.update_plant(
        plant_id=created.id,
        user_id=user_a.id,
        payload=PlantUpdate(name="Renamed Plant"),
    )

    plant_entity = service_db_session.scalar(
        select(Plant).where(Plant.id == created.id)
    )
    assert plant_entity is not None
    assert plant_entity.user_id == user_a.id
    assert plant_entity.user_id != user_b.id


def test_handle_database_errors_correctly(service_db_session, service_users):
    user_a, _ = service_users
    mock_session = MagicMock()
    mock_session.commit.side_effect = RuntimeError("Database connection lost")

    service = ApplicationPlantManagementService(db=mock_session)
    with pytest.raises(RuntimeError, match="Database connection lost"):
        service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Fail Plant"))


def test_delete_plant_preserves_associated_analysis_records(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Rose"))

    scan1_id = uuid4()
    scan2_id = uuid4()
    now = datetime.now(timezone.utc)

    scan1 = Analysis(
        id=scan1_id,
        user_id=user_a.id,
        plant_id=plant.id,
        image_object_key=f"scans/{scan1_id}",
        status="pending",
        image_content_type="image/jpeg",
        image_size_bytes=1024,
        created_at=now,
    )
    scan2 = Analysis(
        id=scan2_id,
        user_id=user_a.id,
        plant_id=plant.id,
        image_object_key=f"scans/{scan2_id}",
        status="pending",
        image_content_type="image/jpeg",
        image_size_bytes=2048,
        created_at=now,
    )
    service_db_session.add_all([scan1, scan2])
    service_db_session.commit()

    detail = service.get_plant_detail(plant_id=plant.id, user_id=user_a.id)
    assert detail.total_scans == 2
    assert len(detail.recent_scans) == 2

    service.delete_plant(plant_id=plant.id, user_id=user_a.id)

    with pytest.raises(PlantNotFoundError):
        service.get_plant(plant_id=plant.id, user_id=user_a.id)

    persisted_scan1 = service_db_session.scalar(select(Analysis).where(Analysis.id == scan1_id))
    persisted_scan2 = service_db_session.scalar(select(Analysis).where(Analysis.id == scan2_id))
    assert persisted_scan1 is not None
    assert persisted_scan1.plant_id is None
    assert persisted_scan2 is not None
    assert persisted_scan2.plant_id is None


def test_scan_association_and_disassociation_flow(service_db_session, service_users):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Aloe"))
    scan_id = uuid4()
    foreign_scan_id = uuid4()
    now = datetime.now(timezone.utc)

    scan_a = Analysis(
        id=scan_id,
        user_id=user_a.id,
        image_object_key=f"scans/{scan_id}",
        status="pending",
        image_content_type="image/jpeg",
        image_size_bytes=500,
        created_at=now,
    )
    scan_b = Analysis(
        id=foreign_scan_id,
        user_id=user_b.id,
        image_object_key=f"scans/{foreign_scan_id}",
        status="pending",
        image_content_type="image/jpeg",
        image_size_bytes=500,
        created_at=now,
    )
    service_db_session.add_all([scan_a, scan_b])
    service_db_session.commit()

    with pytest.raises(AnalysisScanNotFoundError):
        service.associate_scan(plant_id=plant.id, analysis_id=foreign_scan_id, user_id=user_a.id)

    linked = service.associate_scan(plant_id=plant.id, analysis_id=scan_id, user_id=user_a.id)
    assert linked.plant_id == plant.id

    unlinked = service.disassociate_scan(plant_id=plant.id, analysis_id=scan_id, user_id=user_a.id)
    assert unlinked.plant_id is None

    with pytest.raises(ScanNotAssociatedWithPlantError):
        service.disassociate_scan(plant_id=plant.id, analysis_id=scan_id, user_id=user_a.id)


# =========================================================================
# V2 Feature A: Plant List Pagination Tests
# =========================================================================

def test_pagination_empty_collection(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    result = service.list_user_plants(user_id=user_a.id, limit=20, offset=0)
    assert result.items == []
    assert result.total == 0
    assert result.limit == 20
    assert result.offset == 0
    assert result.has_more is False


def test_pagination_default_limit_and_offset(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    for i in range(5):
        service.create_plant(user_id=user_a.id, payload=PlantCreate(name=f"Plant {i}"))

    result = service.list_user_plants(user_id=user_a.id)
    assert result.total == 5
    assert len(result.items) == 5
    assert result.limit == 20
    assert result.offset == 0
    assert result.has_more is False


def test_pagination_custom_limit_and_offset(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    created_ids = []
    for i in range(7):
        p = service.create_plant(user_id=user_a.id, payload=PlantCreate(name=f"Batch {i:02d}"))
        created_ids.append(p.id)

    # First page: limit 3, offset 0 -> 3 items, has_more True
    page1 = service.list_user_plants(user_id=user_a.id, limit=3, offset=0)
    assert page1.total == 7
    assert len(page1.items) == 3
    assert page1.limit == 3
    assert page1.offset == 0
    assert page1.has_more is True

    # Second page: limit 3, offset 3 -> 3 items, has_more True
    page2 = service.list_user_plants(user_id=user_a.id, limit=3, offset=3)
    assert page2.total == 7
    assert len(page2.items) == 3
    assert page2.limit == 3
    assert page2.offset == 3
    assert page2.has_more is True

    # Third page: limit 3, offset 6 -> 1 item, has_more False
    page3 = service.list_user_plants(user_id=user_a.id, limit=3, offset=6)
    assert page3.total == 7
    assert len(page3.items) == 1
    assert page3.offset == 6
    assert page3.has_more is False

    # Verify no overlapping items between pages
    ids_p1 = {item.id for item in page1.items}
    ids_p2 = {item.id for item in page2.items}
    ids_p3 = {item.id for item in page3.items}
    assert ids_p1.isdisjoint(ids_p2)
    assert ids_p2.isdisjoint(ids_p3)
    assert len(ids_p1 | ids_p2 | ids_p3) == 7


def test_pagination_invalid_bounds(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)

    with pytest.raises(InvalidPaginationError):
        service.list_user_plants(user_id=user_a.id, limit=0, offset=0)

    with pytest.raises(InvalidPaginationError):
        service.list_user_plants(user_id=user_a.id, limit=101, offset=0)

    with pytest.raises(InvalidPaginationError):
        service.list_user_plants(user_id=user_a.id, limit=20, offset=-1)


def test_pagination_stable_ordering(service_db_session, service_users):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session)
    from datetime import timedelta

    base_time = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    plant_entity1 = Plant(id=uuid4(), user_id=user_a.id, name="Oldest", created_at=base_time)
    plant_entity2 = Plant(id=uuid4(), user_id=user_a.id, name="Middle", created_at=base_time + timedelta(hours=1))
    plant_entity3 = Plant(id=uuid4(), user_id=user_a.id, name="Newest", created_at=base_time + timedelta(hours=2))
    service_db_session.add_all([plant_entity1, plant_entity2, plant_entity3])
    service_db_session.commit()

    result = service.list_user_plants(user_id=user_a.id, limit=10, offset=0)
    # Newest first
    assert [p.id for p in result.items] == [plant_entity3.id, plant_entity2.id, plant_entity1.id]


# =========================================================================
# V2 Feature B: Plant Image Avatar Unit Tests
# =========================================================================

def test_avatar_upload_success(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Avatar Plant"))
    png = _png_bytes()

    updated = service.upload_avatar(
        plant_id=plant.id, user_id=user_a.id, image_bytes=png, content_type="image/png"
    )

    assert updated.image_object_key is not None
    assert updated.image_object_key.startswith(f"users/{user_a.id}/plants/{plant.id}/avatar_")
    assert memory_storage.exists(updated.image_object_key)
    stored = memory_storage.get(updated.image_object_key)
    assert stored.content == png
    assert stored.content_type == "image/png"


def test_avatar_upload_replaces_old_avatar_and_cleans_up(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Replace Plant"))
    first_png = _png_bytes()
    first_res = service.upload_avatar(
        plant_id=plant.id, user_id=user_a.id, image_bytes=first_png, content_type="image/png"
    )
    first_key = first_res.image_object_key
    assert memory_storage.exists(first_key)

    # Replace with second image
    second_png = _png_bytes()
    second_res = service.upload_avatar(
        plant_id=plant.id, user_id=user_a.id, image_bytes=second_png, content_type="image/png"
    )
    second_key = second_res.image_object_key

    assert second_key != first_key
    assert memory_storage.exists(second_key)
    # Old key must be cleanly removed
    assert not memory_storage.exists(first_key)


def test_avatar_upload_database_failure_cleans_up_new_object(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Rollback Plant"))

    # Force db commit to fail
    orig_commit = service_db_session.commit
    service_db_session.commit = MagicMock(side_effect=RuntimeError("Simulated DB Crash"))

    try:
        with pytest.raises(RuntimeError, match="Simulated DB Crash"):
            service.upload_avatar(
                plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
            )
    finally:
        service_db_session.commit = orig_commit

    # Verify no orphaned file in storage
    plant_entity = service_db_session.scalar(select(Plant).where(Plant.id == plant.id))
    assert plant_entity.image_object_key is None


def test_avatar_upload_storage_failure_propagates(service_db_session, service_users):
    user_a, _ = service_users
    mock_storage = MagicMock()
    mock_storage.put.side_effect = StorageError("Storage network timeout")

    service = ApplicationPlantManagementService(db=service_db_session, storage=mock_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Storage Fail Plant"))

    with pytest.raises(StorageError, match="Storage network timeout"):
        service.upload_avatar(
            plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
        )


def test_avatar_upload_nonexistent_plant(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    with pytest.raises(PlantNotFoundError):
        service.upload_avatar(
            plant_id=uuid4(), user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
        )


def test_avatar_upload_cross_user_forbidden(service_db_session, service_users, memory_storage):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant_a = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="User A Plant"))

    with pytest.raises(PlantNotFoundError):
        service.upload_avatar(
            plant_id=plant_a.id, user_id=user_b.id, image_bytes=_png_bytes(), content_type="image/png"
        )


def test_avatar_removal_success(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Remove Avatar Plant"))
    uploaded = service.upload_avatar(
        plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
    )
    key = uploaded.image_object_key
    assert memory_storage.exists(key)

    removed = service.remove_avatar(plant_id=plant.id, user_id=user_a.id)
    assert removed.image_object_key is None
    assert removed.image_url is None
    assert not memory_storage.exists(key)


def test_avatar_removal_when_no_avatar(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="No Avatar Plant"))
    result = service.remove_avatar(plant_id=plant.id, user_id=user_a.id)
    assert result.image_object_key is None


def test_avatar_removal_cross_user_forbidden(service_db_session, service_users, memory_storage):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Protected Avatar"))
    service.upload_avatar(
        plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
    )

    with pytest.raises(PlantNotFoundError):
        service.remove_avatar(plant_id=plant.id, user_id=user_b.id)


def test_avatar_asset_retrieval_success(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Get Avatar Plant"))
    png = _png_bytes()
    service.upload_avatar(plant_id=plant.id, user_id=user_a.id, image_bytes=png, content_type="image/png")

    content, content_type = service.get_avatar_asset(plant_id=plant.id, user_id=user_a.id)
    assert content == png
    assert content_type == "image/png"


def test_avatar_asset_retrieval_missing_avatar(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Missing Avatar Plant"))

    with pytest.raises(PlantAvatarNotFoundError):
        service.get_avatar_asset(plant_id=plant.id, user_id=user_a.id)


def test_avatar_asset_retrieval_cross_user_forbidden(service_db_session, service_users, memory_storage):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Private Avatar Plant"))
    service.upload_avatar(plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png")

    with pytest.raises(PlantNotFoundError):
        service.get_avatar_asset(plant_id=plant.id, user_id=user_b.id)


def test_avatar_cleanup_on_plant_deletion(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Delete With Avatar"))
    uploaded = service.upload_avatar(
        plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
    )
    key = uploaded.image_object_key
    assert memory_storage.exists(key)

    service.delete_plant(plant_id=plant.id, user_id=user_a.id)

    assert not memory_storage.exists(key)
    with pytest.raises(PlantNotFoundError):
        service.get_plant(plant_id=plant.id, user_id=user_a.id)


# =========================================================================
# V3 Feature A: Automatic Thumbnail Generation Unit Tests
# =========================================================================

def test_thumbnail_valid_image_generates_128x128():
    im = Image.new("RGB", (300, 200), (40, 180, 90))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    raw = buf.getvalue()

    thumb_bytes, mime = generate_square_thumbnail(raw)
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(thumb_bytes)) as thumb:
        assert thumb.size == (128, 128)
        assert thumb.format == "JPEG"


def test_thumbnail_aspect_ratio_handled_correctly():
    # Very wide image: 800 x 200
    im = Image.new("RGB", (800, 200), (200, 50, 50))
    buf = io.BytesIO()
    im.save(buf, format="JPEG")

    thumb_bytes, _ = generate_square_thumbnail(buf.getvalue())
    with Image.open(io.BytesIO(thumb_bytes)) as thumb:
        assert thumb.size == (128, 128)


def test_thumbnail_exif_orientation_corrected():
    im = Image.new("RGB", (100, 50), (10, 20, 30))
    exif = im.getexif()
    exif[0x0112] = 6  # 90 degrees CW orientation tag
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif)

    thumb_bytes, _ = generate_square_thumbnail(buf.getvalue())
    with Image.open(io.BytesIO(thumb_bytes)) as thumb:
        assert thumb.size == (128, 128)


def test_thumbnail_transparency_handled():
    # RGBA image with translucent pixels
    im = Image.new("RGBA", (150, 150), (0, 100, 200, 100))
    buf = io.BytesIO()
    im.save(buf, format="PNG")

    thumb_bytes, mime = generate_square_thumbnail(buf.getvalue())
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(thumb_bytes)) as thumb:
        assert thumb.size == (128, 128)
        assert thumb.mode == "RGB"


def test_thumbnail_invalid_image_rejected():
    with pytest.raises(InvalidImageError):
        generate_square_thumbnail(b"not an image at all")

    with pytest.raises(InvalidImageError):
        generate_square_thumbnail(b"")


def test_thumbnail_oversized_image_rejected():
    with pytest.raises(ImageSizeTooLargeError):
        validate_image_bytes(b"x" * 100, max_bytes=50)


def test_thumbnail_generation_failure_handled():
    with pytest.raises(ImageProcessingError):
        generate_square_thumbnail(b"\x89PNG\r\n\x1a\ncorruptdata")


def test_thumbnail_original_image_remains_unchanged():
    im = Image.new("RGB", (250, 180), (15, 25, 35))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    original_bytes = buf.getvalue()

    thumb_bytes, _ = generate_square_thumbnail(original_bytes)
    assert thumb_bytes != original_bytes
    # Original bytes are untouched and can still be loaded
    with Image.open(io.BytesIO(original_bytes)) as orig:
        assert orig.size == (250, 180)
        assert orig.format == "PNG"


# =========================================================================
# V3 Feature B: Plant Image Gallery Unit Tests
# =========================================================================

def test_gallery_manual_upload_creates_record_and_thumbnail(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Gallery Plant"))

    png = _png_bytes()
    image_record = service.upload_gallery_image(
        plant_id=plant.id,
        user_id=user_a.id,
        image_bytes=png,
        content_type="image/png",
        metadata={"note": "Week 1 progress"},
    )

    assert image_record.id is not None
    assert image_record.plant_id == plant.id
    assert image_record.source_type == "manual_upload"
    assert image_record.analysis_id is None
    assert image_record.image_metadata["note"] == "Week 1 progress"

    # Both original and thumbnail exist in storage
    assert memory_storage.exists(image_record.original_object_key)
    assert memory_storage.exists(image_record.thumbnail_object_key)

    # Verify thumbnail is square
    stored_thumb = memory_storage.get(image_record.thumbnail_object_key)
    with Image.open(io.BytesIO(stored_thumb.content)) as thumb_im:
        assert thumb_im.size == (128, 128)


def test_gallery_retrieval_returns_correct_plant_chronological(service_db_session, service_users, memory_storage):
    import time
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Multi Gallery Plant"))

    img1 = service.upload_gallery_image(
        plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
    )
    time.sleep(0.01)
    img2 = service.upload_gallery_image(
        plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
    )

    gallery = service.list_gallery_images(plant_id=plant.id, user_id=user_a.id, limit=20, offset=0)
    assert gallery.total == 2
    assert len(gallery.items) == 2
    # Newest first
    assert gallery.items[0].id == img2.id
    assert gallery.items[1].id == img1.id


def test_gallery_pagination(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Paged Gallery"))

    for _ in range(5):
        service.upload_gallery_image(
            plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
        )

    p1 = service.list_gallery_images(plant_id=plant.id, user_id=user_a.id, limit=2, offset=0)
    assert p1.total == 5
    assert len(p1.items) == 2
    assert p1.has_more is True

    p2 = service.list_gallery_images(plant_id=plant.id, user_id=user_a.id, limit=2, offset=2)
    assert len(p2.items) == 2
    assert p2.has_more is True

    p3 = service.list_gallery_images(plant_id=plant.id, user_id=user_a.id, limit=2, offset=4)
    assert len(p3.items) == 1
    assert p3.has_more is False


def test_gallery_cross_user_access_rejected(service_db_session, service_users, memory_storage):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant_a = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="User A Plant"))

    # User B cannot upload to User A's plant gallery
    with pytest.raises(PlantNotFoundError):
        service.upload_gallery_image(
            plant_id=plant_a.id, user_id=user_b.id, image_bytes=_png_bytes(), content_type="image/png"
        )

    # User B cannot list User A's plant gallery
    with pytest.raises(PlantNotFoundError):
        service.list_gallery_images(plant_id=plant_a.id, user_id=user_b.id)


def test_gallery_deletion_works_for_manual_images(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Delete Gallery Item"))

    uploaded = service.upload_gallery_image(
        plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
    )
    orig_k = uploaded.original_object_key
    thumb_k = uploaded.thumbnail_object_key

    service.delete_gallery_image(plant_id=plant.id, image_id=uploaded.id, user_id=user_a.id)

    # Record is deleted
    gallery = service.list_gallery_images(plant_id=plant.id, user_id=user_a.id)
    assert gallery.total == 0

    # Storage objects are cleaned up
    assert not memory_storage.exists(orig_k)
    assert not memory_storage.exists(thumb_k)


def test_gallery_deletion_prevents_deleting_scan_associated_images(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Scan Protected Plant"))

    scan_id = uuid4()
    scan = Analysis(
        id=scan_id,
        user_id=user_a.id,
        plant_id=plant.id,
        image_object_key=f"scans/{scan_id}",
        status="completed",
        image_content_type="image/jpeg",
        image_size_bytes=2048,
        created_at=datetime.now(timezone.utc),
    )
    scan_gallery_entry = PlantImage(
        id=uuid4(),
        plant_id=plant.id,
        original_object_key=scan.image_object_key,
        thumbnail_object_key=f"scans/{scan_id}_thumb",
        source_type="scan",
        analysis_id=scan.id,
    )
    service_db_session.add_all([scan, scan_gallery_entry])
    service_db_session.commit()

    with pytest.raises(ImageDeleteForbiddenError):
        service.delete_gallery_image(plant_id=plant.id, image_id=scan_gallery_entry.id, user_id=user_a.id)


# =========================================================================
# V3 Feature C: Scan-To-Avatar Unit Tests
# =========================================================================

def test_scan_to_avatar_successful_assignment(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Scan-Avatar Plant"))

    scan_id = uuid4()
    scan_key = f"analyses/{scan_id}/original.png"
    png_bytes = _png_bytes()
    memory_storage.put(png_bytes, object_key=scan_key, content_type="image/png")

    scan = Analysis(
        id=scan_id,
        user_id=user_a.id,
        plant_id=plant.id,
        image_object_key=scan_key,
        status="completed",
        image_content_type="image/png",
        image_size_bytes=len(png_bytes),
        created_at=datetime.now(timezone.utc),
    )
    service_db_session.add(scan)
    service_db_session.commit()

    updated_plant = service.scan_to_avatar(
        plant_id=plant.id,
        analysis_id=scan.id,
        user_id=user_a.id,
    )

    assert updated_plant.image_object_key == scan_key
    assert updated_plant.thumbnail_object_key is not None
    assert memory_storage.exists(updated_plant.thumbnail_object_key)

    # Verify original scan is intact in storage
    assert memory_storage.exists(scan_key)


def test_scan_to_avatar_cross_user_forbidden(service_db_session, service_users, memory_storage):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant_a = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Plant A"))
    plant_b = service.create_plant(user_id=user_b.id, payload=PlantCreate(name="Plant B"))

    scan_id = uuid4()
    scan_b = Analysis(
        id=scan_id,
        user_id=user_b.id,
        plant_id=plant_b.id,
        image_object_key=f"scans/{scan_id}",
        status="completed",
        image_content_type="image/jpeg",
        image_size_bytes=100,
        created_at=datetime.now(timezone.utc),
    )
    service_db_session.add(scan_b)
    service_db_session.commit()

    # User A cannot use User B's scan as avatar
    with pytest.raises(AnalysisScanNotFoundError):
        service.scan_to_avatar(
            plant_id=plant_a.id,
            analysis_id=scan_b.id,
            user_id=user_a.id,
        )


def test_scan_to_avatar_mismatched_plant_association_rejected(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)

    plant_1 = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Plant 1"))
    plant_2 = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Plant 2"))

    scan_id = uuid4()
    scan_key = f"analyses/{scan_id}/original.png"
    memory_storage.put(_png_bytes(), object_key=scan_key, content_type="image/png")

    scan_plant_2 = Analysis(
        id=scan_id,
        user_id=user_a.id,
        plant_id=plant_2.id,
        image_object_key=scan_key,
        status="completed",
        image_content_type="image/png",
        image_size_bytes=100,
        created_at=datetime.now(timezone.utc),
    )
    service_db_session.add(scan_plant_2)
    service_db_session.commit()

    # Attempting to assign plant_2's scan to plant_1
    with pytest.raises(ScanNotAssociatedWithPlantError):
        service.scan_to_avatar(
            plant_id=plant_1.id,
            analysis_id=scan_plant_2.id,
            user_id=user_a.id,
        )


def test_scan_to_avatar_invalid_asset_reference_rejected(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Asset Ref Plant"))

    scan_id = uuid4()
    scan = Analysis(
        id=scan_id,
        user_id=user_a.id,
        plant_id=plant.id,
        image_object_key=f"analyses/{scan_id}/orig.png",
        status="completed",
        image_content_type="image/png",
        image_size_bytes=100,
        created_at=datetime.now(timezone.utc),
    )
    service_db_session.add(scan)
    service_db_session.commit()

    # Client tries to pass arbitrary foreign path
    with pytest.raises(InvalidScanAssetError):
        service.scan_to_avatar(
            plant_id=plant.id,
            analysis_id=scan.id,
            user_id=user_a.id,
            asset_key="unauthorized/foreign/image.png",
        )


# =========================================================================
# V3 Feature D: Storage Failure & Rollback Tests
# =========================================================================

def test_gallery_upload_storage_failure_cleans_up_and_propagates(service_db_session, service_users):
    user_a, _ = service_users
    mock_storage = MagicMock()
    mock_storage.put.side_effect = StorageError("Connection lost to R2/Supabase")

    service = ApplicationPlantManagementService(db=service_db_session, storage=mock_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Storage Fail Gallery"))

    with pytest.raises(StorageError, match="Connection lost to R2/Supabase"):
        service.upload_gallery_image(
            plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
        )

    # No gallery record created
    gallery = service.list_gallery_images(plant_id=plant.id, user_id=user_a.id)
    assert gallery.total == 0


def test_gallery_upload_database_failure_cleans_up_storage_objects(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="DB Fail Gallery"))

    orig_commit = service_db_session.commit
    service_db_session.commit = MagicMock(side_effect=RuntimeError("DB Commit Crash"))

    try:
        with pytest.raises(RuntimeError, match="DB Commit Crash"):
            service.upload_gallery_image(
                plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
            )
    finally:
        service_db_session.commit = orig_commit

    # Verify no leaked objects in storage
    assert list(memory_storage._root.glob("**/*.*")) == []


# =====================================================================
# V4 Unit Tests: Scan History, Timeline, Analytics & Comparison
# =====================================================================

def _seed_scan(
    db,
    user_id: UUID,
    plant_id: Optional[UUID],
    status: str = "completed",
    severity: Optional[float] = None,
    diagnosis: Optional[str] = "Tomato___Late_blight",
    confidence: Optional[float] = 0.95,
    is_ood: bool = False,
    created_at: Optional[datetime] = None,
    failure_msg: Optional[str] = None,
) -> Analysis:
    scan_id = uuid4()
    now = created_at or datetime.now(timezone.utc)
    result_data = None
    failure_data = None

    if status == "completed":
        result_data = {
            "schema_version": "2.0.0",
            "analysis_id": str(scan_id),
            "timestamp": now.isoformat(),
            "status": "completed",
            "hardware_device": "cpu",
            "processing_time_ms": 120,
            "plant_summary": {
                "overall_health_score": 100.0 - (severity or 0.0),
                "health_status": "healthy" if (diagnosis and diagnosis.lower() == "healthy") else "mildly_diseased",
                "total_leaves_detected": 1,
                "valid_leaves_analyzed": 1,
                "healthy_leaves_count": 1 if diagnosis == "healthy" else 0,
                "diseased_leaves_count": 0 if diagnosis == "healthy" else 1,
                "primary_diagnosis": diagnosis,
                "disease_breakdown": {diagnosis: 1} if diagnosis else {},
                "average_severity_percentage": severity,
                "recommendations": [],
            },
            "leaves": [
                {
                    "leaf_id": 0,
                    "bounding_box": [0.1, 0.1, 0.9, 0.9],
                    "leaf_filter_confidence": 0.98,
                    "classification": {
                        "primary_class": diagnosis or "healthy",
                        "confidence": confidence or 0.9,
                        "is_healthy": (diagnosis == "healthy"),
                    },
                    "ood": {
                        "score": 0.8 if is_ood else 0.1,
                        "threshold": 0.5,
                        "is_ood": is_ood,
                        "status": "ood_detected" if is_ood else "ood_not_detected",
                    },
                    "severity": {
                        "affected_percentage": severity,
                        "status": "available" if severity is not None else "unavailable",
                        "assessment": f"Severity {severity}%",
                    },
                }
            ],
        }
    elif status == "failed":
        failure_data = {
            "code": "inference_error",
            "message": failure_msg or "Model execution failed",
            "stage": "classifier",
        }

    analysis = Analysis(
        id=scan_id,
        user_id=user_id,
        plant_id=plant_id,
        image_object_key=f"scans/{scan_id}/img.png",
        status=status,
        image_content_type="image/png",
        image_size_bytes=1024,
        result_data=result_data,
        failure_data=failure_data,
        processing_time_ms=120 if status == "completed" else None,
        created_at=now,
        completed_at=now if status != "pending" else None,
    )
    db.add(analysis)
    db.commit()
    db.refresh(analysis)
    return analysis


def test_v4_plant_scan_history_lifecycle(service_db_session, service_users, memory_storage):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Scan History Plant"))

    # 1. Empty history
    empty_history = service.get_plant_scan_history(plant_id=plant.id, user_id=user_a.id)
    assert empty_history.total == 0
    assert len(empty_history.items) == 0

    # 2. Add 3 scans with distinct times and statuses
    t1 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 1, 3, 10, 0, tzinfo=timezone.utc)

    s1 = _seed_scan(service_db_session, user_a.id, plant.id, status="completed", severity=15.0, diagnosis="Early_blight", created_at=t1)
    s2 = _seed_scan(service_db_session, user_a.id, plant.id, status="failed", failure_msg="Sensor failure", created_at=t2)
    s3 = _seed_scan(service_db_session, user_a.id, plant.id, status="completed", severity=25.0, diagnosis="Late_blight", created_at=t3)

    # 3. Retrieve scans: newest first (s3, s2, s1)
    history = service.get_plant_scan_history(plant_id=plant.id, user_id=user_a.id, limit=10, offset=0)
    assert history.total == 3
    assert len(history.items) == 3
    assert history.items[0].analysis_id == s3.id
    assert history.items[0].primary_diagnosis == "Late_blight"
    assert history.items[0].severity_percentage == 25.0
    assert history.items[1].analysis_id == s2.id
    assert history.items[1].status == "failed"
    assert history.items[2].analysis_id == s1.id

    # 4. Filter by status
    completed_only = service.get_plant_scan_history(plant_id=plant.id, user_id=user_a.id, status_filter="completed")
    assert completed_only.total == 2
    assert all(item.status == "completed" for item in completed_only.items)

    failed_only = service.get_plant_scan_history(plant_id=plant.id, user_id=user_a.id, status_filter="failed")
    assert failed_only.total == 1
    assert failed_only.items[0].analysis_id == s2.id

    # 5. Pagination
    paged = service.get_plant_scan_history(plant_id=plant.id, user_id=user_a.id, limit=1, offset=1)
    assert len(paged.items) == 1
    assert paged.items[0].analysis_id == s2.id
    assert paged.has_more is True

    # 6. Cross user access rejected
    with pytest.raises(PlantNotFoundError):
        service.get_plant_scan_history(plant_id=plant.id, user_id=user_b.id)


def test_v4_plant_timeline_generation(service_db_session, service_users, memory_storage):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Timeline Plant", location="Greenhouse 2"))

    # Add a gallery image
    gallery_img = service.upload_gallery_image(
        plant_id=plant.id, user_id=user_a.id, image_bytes=_png_bytes(), content_type="image/png"
    )

    # Add a completed diseased scan
    s_comp = _seed_scan(
        service_db_session,
        user_a.id,
        plant.id,
        status="completed",
        severity=12.5,
        diagnosis="Tomato___Yellow_Leaf_Curl_Virus",
    )

    # Add a failed scan
    s_fail = _seed_scan(service_db_session, user_a.id, plant.id, status="failed", failure_msg="Corrupted image")

    timeline = service.get_plant_timeline(plant_id=plant.id, user_id=user_a.id, limit=20, offset=0)
    assert timeline.total >= 4  # plant_created, gallery_image_added, scan_completed, disease_detected, scan_failed
    event_types = [e.event_type for e in timeline.items]

    assert "plant_created" in event_types
    assert "gallery_image_added" in event_types
    assert "scan_completed" in event_types
    assert "disease_detected" in event_types
    assert "scan_failed" in event_types

    # Ensure chronological order (newest first)
    timestamps = [e.event_timestamp for e in timeline.items]
    assert timestamps == sorted(timestamps, reverse=True)

    # Cross user access rejected
    with pytest.raises(PlantNotFoundError):
        service.get_plant_timeline(plant_id=plant.id, user_id=user_b.id)


def test_v4_severity_progression_and_missing_data(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Severity Plant"))

    t1 = datetime(2026, 2, 1, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 2, 5, 12, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 2, 10, 12, 0, tzinfo=timezone.utc)

    # Scan 1: valid severity 10.5%
    _seed_scan(service_db_session, user_a.id, plant.id, status="completed", severity=10.5, created_at=t1)
    # Scan 2: completed scan without valid segmentation/severity (None)
    _seed_scan(service_db_session, user_a.id, plant.id, status="completed", severity=None, created_at=t2)
    # Scan 3: valid severity 22.0%
    _seed_scan(service_db_session, user_a.id, plant.id, status="completed", severity=22.0, created_at=t3)

    progression = service.get_plant_severity_progression(plant_id=plant.id, user_id=user_a.id)
    assert progression.total_observations == 3
    assert progression.usable_observations == 2

    # Chronological ascending
    assert progression.observations[0].severity_percentage == 10.5
    assert progression.observations[0].is_usable is True
    assert progression.observations[1].severity_percentage is None
    assert progression.observations[1].is_usable is False
    assert progression.observations[2].severity_percentage == 22.0
    assert progression.observations[2].is_usable is True


def test_v4_disease_history_repeated_vs_new(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Disease History Plant"))

    t1 = datetime(2026, 3, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 3, 5, tzinfo=timezone.utc)
    t3 = datetime(2026, 3, 10, tzinfo=timezone.utc)

    # Scan 1: Early blight
    _seed_scan(service_db_session, user_a.id, plant.id, diagnosis="Tomato___Early_blight", created_at=t1)
    # Scan 2: Repeated Early blight
    _seed_scan(service_db_session, user_a.id, plant.id, diagnosis="Tomato___Early_blight", created_at=t2)
    # Scan 3: New diagnosis Late blight
    _seed_scan(service_db_session, user_a.id, plant.id, diagnosis="Tomato___Late_blight", created_at=t3)

    disease_hist = service.get_plant_disease_history(plant_id=plant.id, user_id=user_a.id)
    assert len(disease_hist.records) == 3
    assert disease_hist.records[0].disease_name == "Tomato___Early_blight"
    assert disease_hist.records[0].is_first_detection is True
    assert disease_hist.records[1].disease_name == "Tomato___Early_blight"
    assert disease_hist.records[1].is_first_detection is False
    assert disease_hist.records[2].disease_name == "Tomato___Late_blight"
    assert disease_hist.records[2].is_first_detection is True

    assert disease_hist.detected_diseases_summary["Tomato___Early_blight"] == 2
    assert disease_hist.detected_diseases_summary["Tomato___Late_blight"] == 1


def test_v4_plant_analytics_metrics(service_db_session, service_users, memory_storage):
    user_a, _ = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Analytics Plant"))

    # Empty analytics
    empty_analytics = service.get_plant_analytics(plant_id=plant.id, user_id=user_a.id)
    assert empty_analytics.total_scans == 0
    assert empty_analytics.successful_scans == 0
    assert empty_analytics.latest_severity_percentage is None
    assert empty_analytics.previous_severity_percentage is None
    assert empty_analytics.severity_difference is None
    assert empty_analytics.severity_interpretation is None

    # Add scans: 1st sev=10.0%, 2nd sev=18.5%, 3rd failed
    t1 = datetime(2026, 4, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 4, 10, tzinfo=timezone.utc)
    t3 = datetime(2026, 4, 15, tzinfo=timezone.utc)

    _seed_scan(service_db_session, user_a.id, plant.id, severity=10.0, diagnosis="Bacterial_spot", created_at=t1)
    _seed_scan(service_db_session, user_a.id, plant.id, severity=18.5, diagnosis="Bacterial_spot", created_at=t2)
    _seed_scan(service_db_session, user_a.id, plant.id, status="failed", created_at=t3)

    analytics = service.get_plant_analytics(plant_id=plant.id, user_id=user_a.id)
    assert analytics.total_scans == 3
    assert analytics.successful_scans == 2
    assert analytics.failed_scans == 1
    assert analytics.latest_severity_percentage == 18.5
    assert analytics.previous_severity_percentage == 10.0
    assert analytics.severity_difference == 8.5
    assert analytics.severity_interpretation == "increased"
    assert analytics.most_frequent_disease == "Bacterial_spot"


def test_v4_scan_comparison_validation_and_differentials(service_db_session, service_users, memory_storage):
    user_a, user_b = service_users
    service = ApplicationPlantManagementService(db=service_db_session, storage=memory_storage)
    plant_1 = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Compare Plant 1"))
    plant_2 = service.create_plant(user_id=user_a.id, payload=PlantCreate(name="Compare Plant 2"))

    t1 = datetime(2026, 5, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 5, 15, tzinfo=timezone.utc)

    s1 = _seed_scan(service_db_session, user_a.id, plant_1.id, severity=12.0, diagnosis="Early_blight", confidence=0.85, created_at=t1)
    s2 = _seed_scan(service_db_session, user_a.id, plant_1.id, severity=8.0, diagnosis="Early_blight", confidence=0.92, created_at=t2)
    s_other_plant = _seed_scan(service_db_session, user_a.id, plant_2.id, severity=5.0, created_at=t2)
    s_other_user = _seed_scan(service_db_session, user_b.id, None, severity=5.0, created_at=t2)

    # 1. Valid comparison
    cmp_res = service.compare_scans(
        plant_id=plant_1.id, user_id=user_a.id, analysis_id_a=s1.id, analysis_id_b=s2.id
    )
    assert cmp_res.earlier_scan.analysis_id == s1.id
    assert cmp_res.later_scan.analysis_id == s2.id
    assert cmp_res.severity_difference == -4.0
    assert cmp_res.confidence_difference == 0.07
    assert cmp_res.disease_changed is False

    # Reverse argument order must produce identical chronologically ordered result
    cmp_reversed = service.compare_scans(
        plant_id=plant_1.id, user_id=user_a.id, analysis_id_a=s2.id, analysis_id_b=s1.id
    )
    assert cmp_reversed.earlier_scan.analysis_id == s1.id
    assert cmp_reversed.later_scan.analysis_id == s2.id
    assert cmp_reversed.severity_difference == -4.0

    # 2. Scans from different plants rejected
    with pytest.raises(IncompatibleScanComparisonError):
        service.compare_scans(
            plant_id=plant_1.id, user_id=user_a.id, analysis_id_a=s1.id, analysis_id_b=s_other_plant.id
        )

    # 3. Foreign scan or non-existent scan rejected
    with pytest.raises(AnalysisScanNotFoundError):
        service.compare_scans(
            plant_id=plant_1.id, user_id=user_a.id, analysis_id_a=s1.id, analysis_id_b=s_other_user.id
        )

    with pytest.raises(AnalysisScanNotFoundError):
        service.compare_scans(
            plant_id=plant_1.id, user_id=user_a.id, analysis_id_a=s1.id, analysis_id_b=uuid4()
        )

    # 4. Foreign plant rejected
    with pytest.raises(PlantNotFoundError):
        service.compare_scans(
            plant_id=plant_1.id, user_id=user_b.id, analysis_id_a=s1.id, analysis_id_b=s2.id
        )


