"""Plant CRUD, scan associations, pagination, and avatar management enforce account ownership."""

from datetime import datetime, timezone
import io
from uuid import UUID, uuid4

from PIL import Image
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.auth import get_current_user
from app.core.database import Base, get_db
from app.main import app
from app.models import Analysis, User
from app.storage import LocalFileObjectStorage


def _valid_png_bytes() -> bytes:
    image = Image.new("RGB", (32, 32), color=(0, 200, 100))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def plant_client(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False
    )
    owner = User(email="plant-owner@example.test", password_hash="test-hash")
    other = User(email="plant-other@example.test", password_hash="test-hash")
    with session_factory() as session:
        session.add_all([owner, other])
        session.commit()

    test_storage = LocalFileObjectStorage(tmp_path / "plant_storage")

    # Patch storage creation in plants and analyze endpoints
    import app.api.v1.plants as plants_module
    import app.services.plant_management_service as service_module

    monkeypatch.setattr(service_module, "create_object_storage", lambda: test_storage)

    def override_get_db():
        with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: owner
    try:
        with TestClient(app) as client:
            yield client, owner, other, session_factory, test_storage
    finally:
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_plant_crud_and_nullable_metadata(plant_client):
    client, _, _, _, _ = plant_client
    created = client.post(
        "/api/v1/plants",
        json={"name": "Basil", "species": "Ocimum basilicum", "location": "Kitchen"},
    )

    assert created.status_code == 201
    plant = created.json()
    assert plant["name"] == "Basil"
    assert plant["total_scans"] == 0

    listed = client.get("/api/v1/plants")
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert [item["id"] for item in listed.json()["items"]] == [plant["id"]]

    updated = client.patch(
        f"/api/v1/plants/{plant['id']}",
        json={"name": "Kitchen basil", "species": None},
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "Kitchen basil"
    assert updated.json()["species"] is None

    detail = client.get(f"/api/v1/plants/{plant['id']}")
    assert detail.status_code == 200
    assert detail.json()["recent_scans"] == []

    deleted = client.delete(f"/api/v1/plants/{plant['id']}")
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/plants/{plant['id']}").status_code == 404


def test_plant_scan_association_is_owner_scoped(plant_client):
    client, owner, other, session_factory, _ = plant_client
    plant_response = client.post("/api/v1/plants", json={"name": "Tomato"})
    plant_id = plant_response.json()["id"]
    own_scan_id = uuid4()
    other_scan_id = uuid4()
    now = datetime.now(timezone.utc)
    with session_factory() as session:
        session.add_all(
            [
                Analysis(
                    id=own_scan_id,
                    user_id=owner.id,
                    image_object_key=f"test/{uuid4()}",
                    status="pending",
                    image_content_type="image/jpeg",
                    image_size_bytes=100,
                    created_at=now,
                ),
                Analysis(
                    id=other_scan_id,
                    user_id=other.id,
                    image_object_key=f"test/{uuid4()}",
                    status="pending",
                    image_content_type="image/jpeg",
                    image_size_bytes=100,
                    created_at=now,
                ),
            ]
        )
        session.commit()

    associated = client.post(
        f"/api/v1/plants/{plant_id}/scans/{own_scan_id}"
    )
    assert associated.status_code == 200
    assert associated.json()["plant_id"] == plant_id

    cross_user = client.post(
        f"/api/v1/plants/{plant_id}/scans/{other_scan_id}"
    )
    assert cross_user.status_code == 404

    unlinked = client.delete(
        f"/api/v1/plants/{plant_id}/scans/{own_scan_id}"
    )
    assert unlinked.status_code == 200
    assert unlinked.json()["plant_id"] is None


def test_foreign_plant_is_not_visible_or_mutable(plant_client):
    client, _, other, session_factory, _ = plant_client
    from app.models import Plant

    foreign_id = uuid4()
    with session_factory() as session:
        session.add(Plant(id=foreign_id, user_id=other.id, name="Private plant"))
        session.commit()

    assert client.get(f"/api/v1/plants/{foreign_id}").status_code == 404
    assert client.patch(
        f"/api/v1/plants/{foreign_id}", json={"name": "Changed"}
    ).status_code == 404
    assert client.delete(f"/api/v1/plants/{foreign_id}").status_code == 404
    assert all(plant["id"] != str(foreign_id) for plant in client.get("/api/v1/plants").json()["items"])


def test_unauthenticated_requests_are_rejected(plant_client):
    client, owner, _, _, _ = plant_client
    app.dependency_overrides.pop(get_current_user, None)
    try:
        response = client.get("/api/v1/plants")
        assert response.status_code == 401
    finally:
        app.dependency_overrides[get_current_user] = lambda: owner


def test_invalid_plant_payload_returns_validation_error(plant_client):
    client, _, _, _, _ = plant_client
    response = client.post("/api/v1/plants", json={"name": ""})
    assert response.status_code == 422

    response_missing = client.post("/api/v1/plants", json={"species": "Only species"})
    assert response_missing.status_code == 422


def test_delete_plant_preserves_analysis_records(plant_client):
    client, owner, _, session_factory, _ = plant_client
    plant_res = client.post("/api/v1/plants", json={"name": "Preserved Plant"})
    plant_id = UUID(plant_res.json()["id"])

    scan_id = uuid4()
    now = datetime.now(timezone.utc)
    with session_factory() as session:
        session.add(
            Analysis(
                id=scan_id,
                user_id=owner.id,
                plant_id=plant_id,
                image_object_key=f"test/{scan_id}",
                status="pending",
                image_content_type="image/jpeg",
                image_size_bytes=100,
                created_at=now,
            )
        )
        session.commit()

    del_res = client.delete(f"/api/v1/plants/{plant_id}")
    assert del_res.status_code == 204

    with session_factory() as session:
        analysis = session.get(Analysis, scan_id)
        assert analysis is not None
        assert analysis.plant_id is None


# =========================================================================
# V2 API Integration Tests: Pagination & Avatar
# =========================================================================

def test_api_pagination_metadata_and_limits(plant_client):
    client, _, _, _, _ = plant_client

    # Create 5 plants
    for i in range(5):
        client.post("/api/v1/plants", json={"name": f"Paging Plant {i}"})

    # Default pagination
    resp = client.get("/api/v1/plants")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 5
    assert data["limit"] == 20
    assert data["offset"] == 0
    assert data["has_more"] is False
    assert len(data["items"]) == 5

    # Custom limit and offset
    page1 = client.get("/api/v1/plants?limit=2&offset=0")
    assert page1.status_code == 200
    p1_data = page1.json()
    assert len(p1_data["items"]) == 2
    assert p1_data["has_more"] is True

    page2 = client.get("/api/v1/plants?limit=2&offset=2")
    assert page2.status_code == 200
    p2_data = page2.json()
    assert len(p2_data["items"]) == 2
    assert p2_data["has_more"] is True

    # Out of range invalid params
    assert client.get("/api/v1/plants?limit=0").status_code == 422
    assert client.get("/api/v1/plants?limit=101").status_code == 422
    assert client.get("/api/v1/plants?offset=-1").status_code == 422


def test_api_plant_avatar_lifecycle(plant_client):
    client, owner, other, _, storage = plant_client

    # 1. Create plant
    res = client.post("/api/v1/plants", json={"name": "Avatar Test Plant"})
    plant_id = res.json()["id"]

    # 2. Upload avatar
    png_data = _valid_png_bytes()
    upload_res = client.post(
        f"/api/v1/plants/{plant_id}/image",
        files={"file": ("avatar.png", png_data, "image/png")},
    )
    assert upload_res.status_code == 200
    plant_data = upload_res.json()
    assert plant_data["image_object_key"] is not None
    assert plant_data["image_url"] is not None

    # 3. Retrieve avatar image via GET /plants/{plant_id}/image
    get_img = client.get(f"/api/v1/plants/{plant_id}/image")
    assert get_img.status_code == 200
    assert get_img.content == png_data
    assert get_img.headers["content-type"] == "image/png"

    # 4. Detail response includes avatar metadata
    detail_res = client.get(f"/api/v1/plants/{plant_id}")
    assert detail_res.status_code == 200
    assert detail_res.json()["image_object_key"] == plant_data["image_object_key"]

    # 5. Remove avatar
    del_res = client.delete(f"/api/v1/plants/{plant_id}/image")
    assert del_res.status_code == 204

    # 6. Subsequent GET /image returns 404
    assert client.get(f"/api/v1/plants/{plant_id}/image").status_code == 404

    # 7. Plant detail now has null image_object_key
    detail_after = client.get(f"/api/v1/plants/{plant_id}")
    assert detail_after.json()["image_object_key"] is None


def test_api_plant_avatar_validation_and_security(plant_client):
    client, owner, other, session_factory, _ = plant_client

    plant_res = client.post("/api/v1/plants", json={"name": "Validation Plant"})
    plant_id = plant_res.json()["id"]

    # Unsupported format rejection
    unsupported = client.post(
        f"/api/v1/plants/{plant_id}/image",
        files={"file": ("doc.txt", b"plain text", "text/plain")},
    )
    assert unsupported.status_code == 415

    # Corrupted / invalid image bytes rejection
    corrupt = client.post(
        f"/api/v1/plants/{plant_id}/image",
        files={"file": ("fake.png", b"\x89PNG\r\n\x1a\ncorruptcontent", "image/png")},
    )
    assert corrupt.status_code in {400, 415}

    # Cross-user access forbidden
    from app.models import Plant
    foreign_id = uuid4()
    with session_factory() as session:
        session.add(Plant(id=foreign_id, user_id=other.id, name="Other Plant"))
        session.commit()

    cross_upload = client.post(
        f"/api/v1/plants/{foreign_id}/image",
        files={"file": ("avatar.png", _valid_png_bytes(), "image/png")},
    )
    assert cross_upload.status_code == 404

    cross_get = client.get(f"/api/v1/plants/{foreign_id}/image")
    assert cross_get.status_code == 404

    cross_del = client.delete(f"/api/v1/plants/{foreign_id}/image")
    assert cross_del.status_code == 404


def test_api_plant_avatar_thumbnail_stream(plant_client):
    client, _, _, _, _ = plant_client

    res = client.post("/api/v1/plants", json={"name": "Thumb Stream Plant"})
    plant_id = res.json()["id"]

    upload_res = client.post(
        f"/api/v1/plants/{plant_id}/image",
        files={"file": ("avatar.png", _valid_png_bytes(), "image/png")},
    )
    assert upload_res.status_code == 200
    assert upload_res.json()["thumbnail_object_key"] is not None
    assert upload_res.json()["thumbnail_url"] is not None

    # Stream thumbnail
    thumb_res = client.get(f"/api/v1/plants/{plant_id}/thumbnail")
    assert thumb_res.status_code == 200
    assert thumb_res.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(thumb_res.content)) as im:
        assert im.size == (128, 128)


def test_api_plant_gallery_lifecycle(plant_client):
    client, _, _, _, _ = plant_client

    res = client.post("/api/v1/plants", json={"name": "Gallery API Plant"})
    plant_id = res.json()["id"]

    # 1. Upload gallery image
    png_bytes = _valid_png_bytes()
    upload = client.post(
        f"/api/v1/plants/{plant_id}/gallery",
        files={"file": ("progress.png", png_bytes, "image/png")},
    )
    assert upload.status_code == 201
    img_data = upload.json()
    img_id = img_data["id"]
    assert img_data["source_type"] == "manual_upload"
    assert img_data["original_url"] is not None
    assert img_data["thumbnail_url"] is not None

    # 2. List gallery images
    list_res = client.get(f"/api/v1/plants/{plant_id}/gallery")
    assert list_res.status_code == 200
    assert list_res.json()["total"] == 1
    assert list_res.json()["items"][0]["id"] == img_id

    # 3. Stream original and thumbnail assets
    orig_res = client.get(f"/api/v1/plants/{plant_id}/gallery/{img_id}/original")
    assert orig_res.status_code == 200
    assert orig_res.content == png_bytes

    thumb_res = client.get(f"/api/v1/plants/{plant_id}/gallery/{img_id}/thumbnail")
    assert thumb_res.status_code == 200
    assert thumb_res.headers["content-type"] == "image/jpeg"

    # 4. Delete gallery image
    del_res = client.delete(f"/api/v1/plants/{plant_id}/gallery/{img_id}")
    assert del_res.status_code == 204

    # 5. List is now empty
    list_after = client.get(f"/api/v1/plants/{plant_id}/gallery")
    assert list_after.json()["total"] == 0


def test_api_plant_gallery_security_and_validation(plant_client):
    client, owner, other, session_factory, _ = plant_client

    res = client.post("/api/v1/plants", json={"name": "Gallery Sec Plant"})
    plant_id = res.json()["id"]

    # Unsupported format rejection
    bad_upload = client.post(
        f"/api/v1/plants/{plant_id}/gallery",
        files={"file": ("doc.txt", b"plain", "text/plain")},
    )
    assert bad_upload.status_code == 415

    # Cross user access forbidden
    from app.models import Plant
    foreign_id = uuid4()
    with session_factory() as session:
        session.add(Plant(id=foreign_id, user_id=other.id, name="Other Gallery Plant"))
        session.commit()

    cross_upload = client.post(
        f"/api/v1/plants/{foreign_id}/gallery",
        files={"file": ("pic.png", _valid_png_bytes(), "image/png")},
    )
    assert cross_upload.status_code == 404

    cross_list = client.get(f"/api/v1/plants/{foreign_id}/gallery")
    assert cross_list.status_code == 404


def test_api_scan_to_avatar_lifecycle(plant_client):
    client, owner, _, session_factory, storage = plant_client

    # 1. Create plant
    res = client.post("/api/v1/plants", json={"name": "Scan-to-Avatar Plant"})
    plant_id = res.json()["id"]

    # 2. Create scan in DB and storage
    scan_id = uuid4()
    scan_key = f"analyses/{scan_id}/scan.png"
    png_bytes = _valid_png_bytes()
    storage.put(png_bytes, object_key=scan_key, content_type="image/png")

    now = datetime.now(timezone.utc)
    with session_factory() as session:
        session.add(
            Analysis(
                id=scan_id,
                user_id=owner.id,
                plant_id=UUID(plant_id),
                image_object_key=scan_key,
                status="completed",
                image_content_type="image/png",
                image_size_bytes=len(png_bytes),
                created_at=now,
            )
        )
        session.commit()

    # 3. Invoke scan-to-avatar
    s2a_res = client.post(
        f"/api/v1/plants/{plant_id}/avatar/from-scan",
        json={"analysis_id": str(scan_id)},
    )
    assert s2a_res.status_code == 200
    plant_data = s2a_res.json()
    assert plant_data["image_object_key"] == scan_key
    assert plant_data["thumbnail_object_key"] is not None

    # 4. Verify gallery received a scan entry
    gallery_res = client.get(f"/api/v1/plants/{plant_id}/gallery")
    assert gallery_res.json()["total"] >= 1
    scan_gallery_item = next(
        img for img in gallery_res.json()["items"] if img["source_type"] == "scan"
    )
    assert scan_gallery_item["original_object_key"] == scan_key

    # 5. Cannot delete scan gallery item
    cant_del = client.delete(f"/api/v1/plants/{plant_id}/gallery/{scan_gallery_item['id']}")
    assert cant_del.status_code == 403


def test_api_scan_to_avatar_security(plant_client):
    client, owner, other, session_factory, storage = plant_client

    res = client.post("/api/v1/plants", json={"name": "S2A Sec Plant"})
    plant_id = res.json()["id"]

    # Foreign scan belonging to other user
    other_scan_id = uuid4()
    with session_factory() as session:
        session.add(
            Analysis(
                id=other_scan_id,
                user_id=other.id,
                image_object_key=f"scans/{other_scan_id}",
                status="completed",
                image_content_type="image/jpeg",
                image_size_bytes=100,
                created_at=datetime.now(timezone.utc),
            )
        )
        session.commit()

    # Calling with other user's scan fails
    unauth = client.post(
        f"/api/v1/plants/{plant_id}/avatar/from-scan",
        json={"analysis_id": str(other_scan_id)},
    )
    assert unauth.status_code == 404


# =====================================================================
# V4 API Integration Tests: History, Timeline, Analytics, Comparison
# =====================================================================

def test_api_v4_plant_analyses_history(plant_client):
    client, owner, other, session_factory, _ = plant_client

    # 1. Create plant
    res = client.post("/api/v1/plants", json={"name": "History API Plant"})
    plant_id = res.json()["id"]

    # Initially empty
    empty_res = client.get(f"/api/v1/plants/{plant_id}/analyses")
    assert empty_res.status_code == 200
    assert empty_res.json()["total"] == 0

    # 2. Seed scans in DB
    s1_id = uuid4()
    s2_id = uuid4()
    now = datetime.now(timezone.utc)
    with session_factory() as session:
        session.add_all([
            Analysis(
                id=s1_id,
                user_id=owner.id,
                plant_id=UUID(plant_id),
                image_object_key=f"scans/{s1_id}.png",
                status="completed",
                image_content_type="image/png",
                image_size_bytes=1000,
                result_data={
                    "schema_version": "2.0.0",
                    "plant_summary": {
                        "primary_diagnosis": "Tomato___Early_blight",
                        "health_status": "mildly_diseased",
                        "average_severity_percentage": 14.2,
                    },
                    "leaves": [{
                        "leaf_id": 0,
                        "classification": {"confidence": 0.94},
                    }],
                },
                created_at=now,
            ),
            Analysis(
                id=s2_id,
                user_id=owner.id,
                plant_id=UUID(plant_id),
                image_object_key=f"scans/{s2_id}.png",
                status="failed",
                image_content_type="image/png",
                image_size_bytes=1000,
                failure_data={"message": "Model crash"},
                created_at=now,
            ),
        ])
        session.commit()

    # 3. Retrieve history
    hist_res = client.get(f"/api/v1/plants/{plant_id}/analyses")
    assert hist_res.status_code == 200
    assert hist_res.json()["total"] == 2

    # 4. Filter by status
    comp_res = client.get(f"/api/v1/plants/{plant_id}/analyses?status=completed")
    assert comp_res.json()["total"] == 1
    assert comp_res.json()["items"][0]["analysis_id"] == str(s1_id)
    assert comp_res.json()["items"][0]["severity_percentage"] == 14.2


def test_api_v4_plant_timeline_and_analytics(plant_client):
    client, owner, other, session_factory, _ = plant_client

    res = client.post("/api/v1/plants", json={"name": "Timeline API Plant"})
    plant_id = res.json()["id"]

    # Seed completed scan
    s_id = uuid4()
    now = datetime.now(timezone.utc)
    with session_factory() as session:
        session.add(
            Analysis(
                id=s_id,
                user_id=owner.id,
                plant_id=UUID(plant_id),
                image_object_key=f"scans/{s_id}.png",
                status="completed",
                image_content_type="image/png",
                image_size_bytes=1000,
                result_data={
                    "schema_version": "2.0.0",
                    "plant_summary": {
                        "primary_diagnosis": "Tomato___Septoria_leaf_spot",
                        "health_status": "mildly_diseased",
                        "average_severity_percentage": 18.0,
                        "disease_breakdown": {"Tomato___Septoria_leaf_spot": 1},
                    },
                    "leaves": [{
                        "leaf_id": 0,
                        "classification": {"confidence": 0.88},
                    }],
                },
                created_at=now,
            )
        )
        session.commit()

    # Timeline endpoint
    timeline_res = client.get(f"/api/v1/plants/{plant_id}/timeline")
    assert timeline_res.status_code == 200
    assert timeline_res.json()["total"] >= 2  # plant_created, scan_completed, disease_detected

    # Severity history endpoint
    health_res = client.get(f"/api/v1/plants/{plant_id}/health-history")
    assert health_res.status_code == 200
    assert health_res.json()["usable_observations"] == 1
    assert health_res.json()["observations"][0]["severity_percentage"] == 18.0

    # Disease history endpoint
    disease_res = client.get(f"/api/v1/plants/{plant_id}/disease-history")
    assert disease_res.status_code == 200
    assert len(disease_res.json()["records"]) == 1
    assert disease_res.json()["records"][0]["disease_name"] == "Tomato___Septoria_leaf_spot"
    assert disease_res.json()["records"][0]["is_first_detection"] is True

    # Analytics endpoint
    analytics_res = client.get(f"/api/v1/plants/{plant_id}/analytics")
    assert analytics_res.status_code == 200
    data = analytics_res.json()
    assert data["total_scans"] == 1
    assert data["successful_scans"] == 1
    assert data["latest_severity_percentage"] == 18.0
    assert data["most_frequent_disease"] == "Tomato___Septoria_leaf_spot"


def test_api_v4_scan_comparison(plant_client):
    client, owner, other, session_factory, _ = plant_client

    res = client.post("/api/v1/plants", json={"name": "Comparison API Plant"})
    plant_id = res.json()["id"]

    t1 = datetime(2026, 6, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 6, 10, tzinfo=timezone.utc)
    s1_id = uuid4()
    s2_id = uuid4()

    with session_factory() as session:
        session.add_all([
            Analysis(
                id=s1_id,
                user_id=owner.id,
                plant_id=UUID(plant_id),
                image_object_key=f"scans/{s1_id}.png",
                status="completed",
                image_content_type="image/png",
                image_size_bytes=1000,
                result_data={
                    "schema_version": "2.0.0",
                    "plant_summary": {
                        "primary_diagnosis": "Late_blight",
                        "health_status": "mildly_diseased",
                        "average_severity_percentage": 10.0,
                    },
                    "leaves": [{"leaf_id": 0, "classification": {"confidence": 0.85}}],
                },
                created_at=t1,
            ),
            Analysis(
                id=s2_id,
                user_id=owner.id,
                plant_id=UUID(plant_id),
                image_object_key=f"scans/{s2_id}.png",
                status="completed",
                image_content_type="image/png",
                image_size_bytes=1000,
                result_data={
                    "schema_version": "2.0.0",
                    "plant_summary": {
                        "primary_diagnosis": "Late_blight",
                        "health_status": "mildly_diseased",
                        "average_severity_percentage": 16.5,
                    },
                    "leaves": [{"leaf_id": 0, "classification": {"confidence": 0.90}}],
                },
                created_at=t2,
            ),
        ])
        session.commit()

    # Valid comparison
    cmp_res = client.get(f"/api/v1/plants/{plant_id}/compare?analysis_a={s1_id}&analysis_b={s2_id}")
    assert cmp_res.status_code == 200
    cmp_data = cmp_res.json()
    assert cmp_data["severity_difference"] == 6.5
    assert cmp_data["confidence_difference"] == 0.05
    assert cmp_data["disease_changed"] is False

    # Incompatible comparison: scan from unassociated plant
    foreign_scan_id = uuid4()
    with session_factory() as session:
        session.add(
            Analysis(
                id=foreign_scan_id,
                user_id=owner.id,
                plant_id=None,
                image_object_key=f"scans/{foreign_scan_id}.png",
                status="completed",
                image_content_type="image/png",
                image_size_bytes=1000,
                created_at=t1,
            )
        )
        session.commit()

    bad_cmp = client.get(f"/api/v1/plants/{plant_id}/compare?analysis_a={s1_id}&analysis_b={foreign_scan_id}")
    assert bad_cmp.status_code == 400


