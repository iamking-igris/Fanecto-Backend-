import math
import sqlite3
import uuid

import pytest


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _register(client, role: str) -> tuple[str, str]:
    """Register a fresh user (unique email — rows persist across tests)."""
    email = f"{role}-{uuid.uuid4().hex}@example.com"
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "password123",
            "first_name": "Test",
            "last_name": "User",
            "role": role,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return data["access_token"], data["user"]["id"]


def _create_property(client, token: str, **overrides) -> dict:
    payload = {
        "title": "Sunny two bedroom flat",
        "description": "A lovely test listing near the bus stop",
        "property_type": "flat",
        "state": "Lagos",
        "area": "Yaba",
        "address_line": "12 Test Street",
        "latitude": 6.51,
        "longitude": 3.38,
        "rent_amount": 750_000,
        "rent_frequency": "annually",
        "bedrooms": 2,
        "bathrooms": 1,
    }
    payload.update(overrides)
    resp = client.post("/api/v1/properties", json=payload, headers=_headers(token))
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_create_property_returns_extended_fields(client):
    token, user_id = _register(client, "landlord")
    prop = _create_property(client, token)
    assert prop["owner_user_id"] == user_id
    assert prop["description"] == "A lovely test listing near the bus stop"
    assert prop["address_line"] == "12 Test Street"
    assert prop["bedrooms"] == 2
    assert prop["bathrooms"] == 1
    assert prop["images"] == []
    assert prop["amenities"] is None
    assert prop["created_at"]
    assert prop["published_at"] is None
    assert prop["status"] == "draft"
    assert prop["verification_status"] == "unverified"


def test_get_property_by_id(client):
    token, _ = _register(client, "landlord")
    prop = _create_property(client, token)
    resp = client.get(f"/api/v1/properties/{prop['id']}", headers=_headers(token))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["id"] == prop["id"]
    assert data["created_at"] == prop["created_at"]
    assert data["images"] == []
    assert data["description"] == prop["description"]


def test_property_lifecycle_create_list_get_patch_publish(client):
    token, _ = _register(client, "landlord")
    prop = _create_property(client, token)
    pid = prop["id"]

    # Drafts stay off the public list, even when status=draft is requested.
    resp = client.get("/api/v1/properties?status=draft")
    assert resp.status_code == 200
    assert pid not in [p["id"] for p in resp.json()]

    # The owner still sees the draft.
    resp = client.get("/api/v1/properties?mine=true", headers=_headers(token))
    assert resp.status_code == 200
    assert pid in [p["id"] for p in resp.json()]

    # Public (default) list only has published properties
    resp = client.get("/api/v1/properties")
    assert resp.status_code == 200
    assert pid not in [p["id"] for p in resp.json()]

    # GET by id — drafts are visible to the owner
    resp = client.get(f"/api/v1/properties/{pid}", headers=_headers(token))
    assert resp.status_code == 200
    assert resp.json()["title"] == prop["title"]

    # PATCH updates only provided fields; status/verification untouched
    resp = client.patch(
        f"/api/v1/properties/{pid}",
        json={
            "title": "Renamed two bedroom flat",
            "rent_amount": 900_000,
            "amenities": ["wifi", "ac", "parking"],
        },
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert updated["title"] == "Renamed two bedroom flat"
    assert updated["rent_amount"] == 900_000
    assert updated["amenities"] == ["wifi", "ac", "parking"]
    assert updated["bedrooms"] == 2  # untouched field survives
    assert updated["status"] == "draft"
    assert updated["verification_status"] == "unverified"
    assert updated["published_at"] is None

    # Publish
    resp = client.post(f"/api/v1/properties/{pid}/publish", headers=_headers(token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "published"
    assert resp.json()["published_at"]

    # Now it shows up in the public list
    resp = client.get("/api/v1/properties")
    assert resp.status_code == 200
    assert pid in [p["id"] for p in resp.json()]


def test_patch_requires_auth(client):
    token, _ = _register(client, "landlord")
    prop = _create_property(client, token)
    resp = client.patch(
        f"/api/v1/properties/{prop['id']}", json={"title": "No token should fail"}
    )
    assert resp.status_code == 401


def test_patch_forbidden_for_other_landlord(client):
    owner_token, _ = _register(client, "landlord")
    prop = _create_property(client, owner_token)
    other_token, _ = _register(client, "landlord")
    resp = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={"title": "Hijacked title attempt"},
        headers=_headers(other_token),
    )
    assert resp.status_code == 403
    # property unchanged
    resp = client.get(f"/api/v1/properties/{prop['id']}", headers=_headers(owner_token))
    assert resp.json()["title"] == "Sunny two bedroom flat"


def test_patch_validation(client):
    token, _ = _register(client, "landlord")
    prop = _create_property(client, token)
    resp = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={"rent_amount": 0},
        headers=_headers(token),
    )
    assert resp.status_code == 422
    resp = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={"title": "ab"},
        headers=_headers(token),
    )
    assert resp.status_code == 422
    # nothing was applied
    resp = client.get(f"/api/v1/properties/{prop['id']}", headers=_headers(token))
    assert resp.json()["rent_amount"] == 750_000
    assert resp.json()["title"] == "Sunny two bedroom flat"


def test_saved_flow(client):
    landlord_token, _ = _register(client, "landlord")
    prop = _create_property(client, landlord_token)
    pid = prop["id"]
    student_token, _ = _register(client, "student")

    # save
    resp = client.post(f"/api/v1/properties/{pid}/save", headers=_headers(student_token))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"saved": True}

    # saved list contains it
    resp = client.get("/api/v1/properties/saved", headers=_headers(student_token))
    assert resp.status_code == 200
    assert pid in [p["id"] for p in resp.json()]

    # delete save
    resp = client.delete(
        f"/api/v1/properties/{pid}/save", headers=_headers(student_token)
    )
    assert resp.status_code == 200
    assert resp.json() == {"saved": False}

    # idempotent — no 404 when the row is already gone
    resp = client.delete(
        f"/api/v1/properties/{pid}/save", headers=_headers(student_token)
    )
    assert resp.status_code == 200
    assert resp.json() == {"saved": False}

    # list empty again
    resp = client.get("/api/v1/properties/saved", headers=_headers(student_token))
    assert resp.status_code == 200
    assert pid not in [p["id"] for p in resp.json()]


def test_saved_requires_auth(client):
    resp = client.get("/api/v1/properties/saved")
    assert resp.status_code == 401


def test_mine_filter(client):
    landlord_token, _ = _register(client, "landlord")
    prop = _create_property(client, landlord_token)
    pid = prop["id"]
    # publish so the default status filter includes it
    resp = client.post(f"/api/v1/properties/{pid}/publish", headers=_headers(landlord_token))
    assert resp.status_code == 200

    # owner sees their own property
    resp = client.get("/api/v1/properties?mine=true", headers=_headers(landlord_token))
    assert resp.status_code == 200
    assert pid in [p["id"] for p in resp.json()]

    # another user sees none of it
    other_token, _ = _register(client, "landlord")
    resp = client.get("/api/v1/properties?mine=true", headers=_headers(other_token))
    assert resp.status_code == 200
    assert pid not in [p["id"] for p in resp.json()]

    # mine=true requires authentication
    resp = client.get("/api/v1/properties?mine=true")
    assert resp.status_code == 401


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Same mean-Earth radius the SQL filter uses (6371 km)."""
    radius = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    half = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlng / 2) ** 2
    )
    return 2 * radius * math.asin(math.sqrt(half))


def _publish(client, token: str, prop_id: str) -> None:
    resp = client.post(f"/api/v1/properties/{prop_id}/publish", headers=_headers(token))
    assert resp.status_code == 200, resp.text


def test_location_columns_and_index(client):
    # Touch the app so the sqlite schema exists, then inspect it.
    assert client.get("/health").status_code == 200
    conn = sqlite3.connect("./test_fanecto.db")
    try:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(properties)")}
        for name in (
            "latitude",
            "longitude",
            "formatted_address",
            "google_place_id",
            "city",
        ):
            assert name in columns
            assert columns[name][3] == 0  # nullable
        indexes = [row[1] for row in conn.execute("PRAGMA index_list(properties)")]
        assert "ix_properties_latitude_longitude" in indexes
    finally:
        conn.close()


def test_create_and_update_location_round_trip(client):
    token, _ = _register(client, "landlord")
    prop = _create_property(
        client,
        token,
        city="  Lagos  ",
        formatted_address="  12 Herbert Macaulay Way, Yaba, Lagos, Nigeria  ",
        google_place_id=" ChIJtestPlaceYaba ",
        latitude=6.5095,
        longitude=3.3712,
    )
    assert prop["city"] == "Lagos"
    assert prop["formatted_address"] == "12 Herbert Macaulay Way, Yaba, Lagos, Nigeria"
    assert prop["google_place_id"] == "ChIJtestPlaceYaba"
    assert prop["latitude"] == pytest.approx(6.5095, abs=1e-6)
    assert prop["longitude"] == pytest.approx(3.3712, abs=1e-6)
    assert prop["distance_km"] is None
    assert prop["state"] == "Lagos"
    assert prop["area"] == "Yaba"
    assert prop["address_line"] == "12 Test Street"

    resp = client.get(f"/api/v1/properties/{prop['id']}", headers=_headers(token))
    assert resp.status_code == 200
    fetched = resp.json()
    assert fetched["google_place_id"] == "ChIJtestPlaceYaba"
    assert fetched["formatted_address"] == prop["formatted_address"]
    assert fetched["city"] == "Lagos"
    assert fetched["distance_km"] is None

    # One coordinate may change when the other is already stored.
    resp = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={"latitude": 6.52, "city": "Abuja", "state": "FCT"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert updated["latitude"] == pytest.approx(6.52, abs=1e-6)
    assert updated["longitude"] == pytest.approx(3.3712, abs=1e-6)
    assert updated["city"] == "Abuja"
    assert updated["state"] == "FCT"
    assert updated["google_place_id"] == "ChIJtestPlaceYaba"

    # Clearing the pin clears both coordinates and leaves the address text.
    resp = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={
            "latitude": None,
            "longitude": None,
            "google_place_id": None,
            "formatted_address": None,
        },
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    cleared = resp.json()
    assert cleared["latitude"] is None
    assert cleared["longitude"] is None
    assert cleared["google_place_id"] is None
    assert cleared["formatted_address"] is None
    assert cleared["address_line"] == "12 Test Street"
    assert cleared["city"] == "Abuja"


def test_location_coordinate_validation(client):
    token, _ = _register(client, "landlord")

    def _post(**overrides) -> object:
        payload = {
            "title": "Coordinate check listing",
            "property_type": "flat",
            "state": "Lagos",
            "area": "Yaba",
            "rent_amount": 500_000,
        }
        payload.update(overrides)
        return client.post("/api/v1/properties", json=payload, headers=_headers(token))

    for bad in (
        {"latitude": 90.0001, "longitude": 3.3},
        {"latitude": -90.0001, "longitude": 3.3},
        {"latitude": 6.5, "longitude": 180.0001},
        {"latitude": 6.5, "longitude": -180.0001},
        {"latitude": 6.5},
        {"longitude": 3.3},
        {"latitude": 6.5, "longitude": None},
    ):
        resp = _post(**bad)
        assert resp.status_code == 422, (bad, resp.text)

    # Edges of the allowed range, and a listing with no pin at all.
    resp = _post(latitude=90, longitude=180)
    assert resp.status_code == 200, resp.text
    assert resp.json()["latitude"] == pytest.approx(90)
    assert resp.json()["longitude"] == pytest.approx(180)

    resp = _post(latitude=-90, longitude=-180)
    assert resp.status_code == 200, resp.text

    resp = _post()
    assert resp.status_code == 200, resp.text
    assert resp.json()["latitude"] is None
    assert resp.json()["longitude"] is None
    assert resp.json()["city"] is None
    assert resp.json()["formatted_address"] is None
    assert resp.json()["google_place_id"] is None

    resp = _post(formatted_address="x" * 501, latitude=6.5, longitude=3.3)
    assert resp.status_code == 422
    resp = _post(google_place_id="p" * 513, latitude=6.5, longitude=3.3)
    assert resp.status_code == 422
    resp = _post(city="c" * 129, latitude=6.5, longitude=3.3)
    assert resp.status_code == 422

    prop = _create_property(client, token, latitude=None, longitude=None)
    assert prop["latitude"] is None
    # A single coordinate cannot be written onto a row that has neither.
    resp = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={"latitude": 6.5},
        headers=_headers(token),
    )
    assert resp.status_code == 422
    assert "latitude and longitude" in resp.text
    resp = client.get(f"/api/v1/properties/{prop['id']}", headers=_headers(token))
    assert resp.json()["latitude"] is None
    assert resp.json()["longitude"] is None

    pinned = _create_property(client, token)
    resp = client.patch(
        f"/api/v1/properties/{pinned['id']}",
        json={"latitude": None},
        headers=_headers(token),
    )
    assert resp.status_code == 422
    assert "latitude and longitude" in resp.text
    resp = client.get(f"/api/v1/properties/{pinned['id']}", headers=_headers(token))
    assert resp.json()["latitude"] == pytest.approx(6.51, abs=1e-6)
    assert resp.json()["longitude"] == pytest.approx(3.38, abs=1e-6)


def test_property_geo_filters(client):
    token, _ = _register(client, "landlord")
    # Rows persist across tests, so this cluster uses an area nothing else uses.
    # Coordinates sit well away from the Lagos pins other tests publish.
    area = f"Geo{uuid.uuid4().hex[:16]}"
    origin = (12.0, 8.5)
    here = _create_property(
        client,
        token,
        title="Kano pin at the search origin",
        state="Kano",
        city="Kano",
        area=area,
        latitude=origin[0],
        longitude=origin[1],
        formatted_address="Nasarawa, Kano, Nigeria",
        google_place_id="ChIJkanoOrigin",
    )
    nearby = _create_property(
        client,
        token,
        title="Kano pin about one kilometre north",
        state="Kano",
        city="Kano",
        area=area,
        latitude=12.009,
        longitude=8.5,
    )
    far = _create_property(
        client,
        token,
        title="Kano pin about ten kilometres north",
        state="Kano",
        city="Kano",
        area=area,
        latitude=12.09,
        longitude=8.5,
    )
    unpinned = _create_property(
        client,
        token,
        title="Kano listing with no pin",
        state="Kano",
        city="Kano",
        area=area,
        latitude=None,
        longitude=None,
    )
    for prop in (here, nearby, far, unpinned):
        _publish(client, token, prop["id"])

    resp = client.get(
        "/api/v1/properties",
        params={
            "state": "Kano",
            "area": area,
            "lat": origin[0],
            "lng": origin[1],
            "radius_km": 2,
        },
    )
    assert resp.status_code == 200, resp.text
    found = {item["id"]: item for item in resp.json()}
    assert set(found) == {here["id"], nearby["id"]}
    assert found[here["id"]]["distance_km"] == pytest.approx(0, abs=0.001)
    expected_nearby = round(_haversine_km(origin[0], origin[1], 12.009, 8.5), 3)
    assert found[nearby["id"]]["distance_km"] == pytest.approx(expected_nearby, abs=0.01)
    assert found[here["id"]]["distance_km"] < found[nearby["id"]]["distance_km"]
    # Near results are ordered nearest first.
    ordered = [item["id"] for item in resp.json()]
    assert ordered.index(here["id"]) < ordered.index(nearby["id"])

    resp = client.get(
        "/api/v1/properties",
        params={
            "min_lat": 11.99,
            "max_lat": 12.02,
            "min_lng": 8.49,
            "max_lng": 8.51,
            "state": "Kano",
            "area": area,
        },
    )
    assert resp.status_code == 200, resp.text
    boxed = {item["id"] for item in resp.json()}
    assert boxed == {here["id"], nearby["id"]}
    assert all(item["distance_km"] is None for item in resp.json())

    # Bounding box and radius intersect.
    resp = client.get(
        "/api/v1/properties",
        params={
            "state": "Kano",
            "area": area,
            "min_lat": 11.99,
            "max_lat": 12.2,
            "min_lng": 8.4,
            "max_lng": 8.6,
            "lat": origin[0],
            "lng": origin[1],
            "radius_km": 2,
        },
    )
    assert resp.status_code == 200, resp.text
    assert {item["id"] for item in resp.json()} == {here["id"], nearby["id"]}

    # The far pin is inside a wider box and outside the 2 km circle.
    resp = client.get(
        "/api/v1/properties",
        params={
            "state": "Kano",
            "area": area,
            "min_lat": 11.9,
            "max_lat": 12.2,
            "min_lng": 8.4,
            "max_lng": 8.6,
        },
    )
    assert resp.status_code == 200
    assert far["id"] in {item["id"] for item in resp.json()}
    assert unpinned["id"] not in {item["id"] for item in resp.json()}

    for params in (
        {"min_lat": 11.9},
        {"min_lat": 11.9, "max_lat": 12.2, "min_lng": 8.4},
        {"lat": 12.0},
        {"lat": 12.0, "lng": 8.5},
        {"radius_km": 2},
        {"min_lat": 12.2, "max_lat": 11.9, "min_lng": 8.4, "max_lng": 8.6},
        {"min_lat": 11.9, "max_lat": 12.2, "min_lng": 8.6, "max_lng": 8.4},
        {"lat": 91, "lng": 8.5, "radius_km": 2},
        {"lat": 12, "lng": 8.5, "radius_km": 0},
        {"lat": 12, "lng": 8.5, "radius_km": -1},
    ):
        resp = client.get("/api/v1/properties", params=params)
        assert resp.status_code == 422, (params, resp.text)


def test_agent_listing_verification_optional_only_in_test_mode(client, monkeypatch):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "rent_checkout", "mock")
    token, agent_id = _register(client, "agent")
    headers = _headers(token)
    me = client.get("/api/v1/auth/me", headers=headers).json()
    assert me["agent_listing_test_mode"] is True
    assert me["verification_status"] == "unverified"
    assert me["fanecto_verified"] is False

    listing = _create_property(client, token)
    assert listing["owner_user_id"] == agent_id
    published = client.post(f"/api/v1/properties/{listing['id']}/publish", headers=headers)
    assert published.status_code == 200, published.text
    assert published.json()["status"] == "published"

    other_token, _ = _register(client, "agent")
    other = client.post(f"/api/v1/properties/{listing['id']}/publish", headers=_headers(other_token))
    assert other.status_code in (403, 404)

    monkeypatch.setattr(settings, "rent_checkout", "disabled")
    # Distinct title: an identical rapid repost now returns the first listing.
    draft = _create_property(client, token, title="Second agent draft listing")
    assert client.get("/api/v1/auth/me", headers=headers).json()["agent_listing_test_mode"] is False
    denied = client.post(f"/api/v1/properties/{draft['id']}/publish", headers=headers)
    assert denied.status_code == 403, denied.text


def test_agent_listing_policy_blocks_production_bypass(monkeypatch):
    from types import SimpleNamespace

    from app.core.config import get_settings
    from app.services.agent_listing_policy import agent_listing_test_enabled, can_publish_agent

    settings = get_settings()
    agent = SimpleNamespace(role="agent", account_status="active", verification_status="unverified")
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "rent_checkout", "mock")
    assert can_publish_agent(agent)
    agent.account_status = "suspended"
    assert not can_publish_agent(agent)
    agent.account_status = "active"
    monkeypatch.setattr(settings, "environment", "production")
    assert not agent_listing_test_enabled()
    assert not can_publish_agent(agent)
    agent.verification_status = "verified"
    assert can_publish_agent(agent)
