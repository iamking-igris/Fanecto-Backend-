import uuid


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
    resp = client.get(f"/api/v1/properties/{prop['id']}")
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

    # Drafts appear when explicitly requested
    resp = client.get("/api/v1/properties?status=draft")
    assert resp.status_code == 200
    assert pid in [p["id"] for p in resp.json()]

    # Public (default) list only has published properties
    resp = client.get("/api/v1/properties")
    assert resp.status_code == 200
    assert pid not in [p["id"] for p in resp.json()]

    # GET by id
    resp = client.get(f"/api/v1/properties/{pid}")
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
    resp = client.get(f"/api/v1/properties/{prop['id']}")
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
    resp = client.get(f"/api/v1/properties/{prop['id']}")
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
