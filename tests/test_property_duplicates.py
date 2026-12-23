"""Duplicate listing creates, Idempotency-Key replay, and mine-list uniqueness."""

import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone


def _headers(token: str, idempotency_key: str | None = None) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _register(client, role: str) -> tuple[str, str]:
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


def _payload(**overrides) -> dict:
    payload = {
        "title": "Duplicate-guard two bedroom flat",
        "description": "Same wizard submission retried",
        "property_type": "flat",
        "state": "Lagos",
        "city": "Lagos",
        "area": f"Dup{uuid.uuid4().hex[:12]}",
        "address_line": "18 Retry Street",
        "formatted_address": "18 Retry Street, Yaba, Lagos",
        "google_place_id": "ChIJretryPlace",
        "latitude": 6.51,
        "longitude": 3.38,
        "rent_amount": 750_000,
        "rent_frequency": "annually",
        "bedrooms": 2,
        "bathrooms": 1,
        "amenities": ["wifi", "parking"],
    }
    payload.update(overrides)
    return payload


def _create(client, token: str, payload: dict, idempotency_key: str | None = None):
    return client.post(
        "/api/v1/properties",
        json=payload,
        headers=_headers(token, idempotency_key),
    )


def _ids(rows: list[dict]) -> list[str]:
    return [row["id"] for row in rows]


def _db_path() -> str:
    return os.environ["DATABASE_URL"].split("///", 1)[1]


def test_single_create_appears_once_on_mine_and_public_lists(client):
    token, _ = _register(client, "landlord")
    payload = _payload()
    created = _create(client, token, payload)
    assert created.status_code == 200, created.text
    pid = created.json()["id"]

    mine = client.get("/api/v1/properties/mine", headers=_headers(token))
    assert mine.status_code == 200, mine.text
    mine_ids = _ids(mine.json())
    assert mine_ids.count(pid) == 1
    assert len(mine_ids) == len(set(mine_ids))

    alias = client.get("/api/v1/properties?mine=true", headers=_headers(token))
    assert alias.status_code == 200, alias.text
    alias_ids = _ids(alias.json())
    assert alias_ids.count(pid) == 1
    assert len(alias_ids) == len(set(alias_ids))

    published = client.post(f"/api/v1/properties/{pid}/publish", headers=_headers(token))
    assert published.status_code == 200, published.text
    public = client.get("/api/v1/properties", params={"area": payload["area"]})
    assert public.status_code == 200, public.text
    public_ids = _ids(public.json())
    assert public_ids.count(pid) == 1
    assert len(public_ids) == len(set(public_ids))


def test_identical_rapid_repost_returns_the_same_listing(client):
    token, _ = _register(client, "landlord")
    payload = _payload()
    first = _create(client, token, payload)
    assert first.status_code == 200, first.text
    second = _create(client, token, payload)
    assert second.status_code == 200, second.text
    assert second.json()["id"] == first.json()["id"]

    mine = client.get("/api/v1/properties/mine", headers=_headers(token)).json()
    matching = [row for row in mine if row["title"] == payload["title"]]
    assert len(matching) == 1
    assert matching[0]["id"] == first.json()["id"]


def test_retry_after_publish_does_not_insert_a_second_row(client):
    token, _ = _register(client, "landlord")
    payload = _payload()
    created = _create(client, token, payload).json()
    published = client.post(
        f"/api/v1/properties/{created['id']}/publish", headers=_headers(token)
    )
    assert published.status_code == 200, published.text

    retry = _create(client, token, payload)
    assert retry.status_code == 200, retry.text
    assert retry.json()["id"] == created["id"]
    assert retry.json()["status"] == "published"

    mine = client.get("/api/v1/properties/mine", headers=_headers(token)).json()
    assert [row["id"] for row in mine].count(created["id"]) == 1
    public = client.get("/api/v1/properties", params={"area": payload["area"]}).json()
    assert [row["id"] for row in public].count(created["id"]) == 1


def test_distinct_listings_and_later_identical_creates_still_insert(client):
    token, _ = _register(client, "landlord")
    payload = _payload()
    first = _create(client, token, payload).json()

    different_title = _create(client, token, _payload(area=payload["area"], title="Another flat"))
    assert different_title.status_code == 200, different_title.text
    assert different_title.json()["id"] != first["id"]

    different_price = _create(
        client, token, {**payload, "rent_amount": payload["rent_amount"] + 10_000}
    )
    assert different_price.status_code == 200, different_price.text
    assert different_price.json()["id"] != first["id"]

    different_address = _create(
        client, token, {**payload, "address_line": "19 Retry Street"}
    )
    assert different_address.status_code == 200, different_address.text
    assert different_address.json()["id"] != first["id"]

    # After the short window, the same landlord may list an identical unit again.
    conn = sqlite3.connect(_db_path())
    try:
        aged = (datetime.now(timezone.utc) - timedelta(seconds=45)).isoformat()
        conn.execute(
            "UPDATE properties SET created_at = ? WHERE id = ?",
            (aged, first["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    later = _create(client, token, payload)
    assert later.status_code == 200, later.text
    assert later.json()["id"] != first["id"]


def test_deleted_listing_does_not_block_a_new_identical_create(client):
    token, _ = _register(client, "landlord")
    payload = _payload()
    first = _create(client, token, payload).json()
    deleted = client.delete(f"/api/v1/properties/{first['id']}", headers=_headers(token))
    assert deleted.status_code == 200, deleted.text

    again = _create(client, token, payload)
    assert again.status_code == 200, again.text
    assert again.json()["id"] != first["id"]
    mine = client.get("/api/v1/properties/mine", headers=_headers(token)).json()
    assert first["id"] not in _ids(mine)
    assert again.json()["id"] in _ids(mine)


def test_idempotency_key_replays_the_original_create(client):
    token, _ = _register(client, "landlord")
    payload = _payload()
    key = f"listing-{uuid.uuid4().hex}"
    first = _create(client, token, payload, idempotency_key=key)
    assert first.status_code == 200, first.text

    replay = _create(client, token, payload, idempotency_key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first.json()["id"]

    conflict = _create(
        client,
        token,
        {**payload, "title": "Changed title on reused key"},
        idempotency_key=key,
    )
    assert conflict.status_code == 409, conflict.text

    mine = client.get("/api/v1/properties/mine", headers=_headers(token)).json()
    assert _ids(mine).count(first.json()["id"]) == 1
    assert len(mine) == 1


def test_idempotency_key_still_replays_after_the_rapid_window(client):
    token, _ = _register(client, "landlord")
    payload = _payload()
    key = f"listing-{uuid.uuid4().hex}"
    first = _create(client, token, payload, idempotency_key=key).json()

    conn = sqlite3.connect(_db_path())
    try:
        aged = (datetime.now(timezone.utc) - timedelta(seconds=45)).isoformat()
        conn.execute(
            "UPDATE properties SET created_at = ? WHERE id = ?",
            (aged, first["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    replay = _create(client, token, payload, idempotency_key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first["id"]


def test_blank_or_overlong_idempotency_key_is_rejected(client):
    token, _ = _register(client, "landlord")
    payload = _payload()
    blank = _create(client, token, payload, idempotency_key="   ")
    assert blank.status_code == 422, blank.text
    too_long = _create(client, token, payload, idempotency_key="k" * 129)
    assert too_long.status_code == 422, too_long.text


def test_two_landlords_can_create_the_same_listing_payload(client):
    first_token, _ = _register(client, "landlord")
    second_token, _ = _register(client, "landlord")
    payload = _payload()
    first = _create(client, first_token, payload)
    second = _create(client, second_token, payload)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["id"] != second.json()["id"]


def test_patch_after_create_is_not_treated_as_a_duplicate_submit(client):
    token, _ = _register(client, "landlord")
    payload = _payload()
    created = _create(client, token, payload).json()
    patched = client.patch(
        f"/api/v1/properties/{created['id']}",
        json={"title": "Renamed after create", "rent_amount": 800_000},
        headers=_headers(token),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["title"] == "Renamed after create"

    # A later create with a different title is a new listing.
    other = _create(client, token, {**payload, "title": "Brand new listing title"})
    assert other.status_code == 200, other.text
    assert other.json()["id"] != created["id"]


def test_agent_owned_listing_is_not_duplicated_in_mine(client):
    token, agent_id = _register(client, "agent")
    payload = _payload(title="Agent inventory uniqueness flat")
    created = _create(client, token, payload)
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["owner_user_id"] == agent_id
    assert body["agent_user_id"] == agent_id

    retry = _create(client, token, payload)
    assert retry.json()["id"] == body["id"]

    for path in ("/api/v1/properties/mine", "/api/v1/properties?mine=true"):
        rows = client.get(path, headers=_headers(token)).json()
        ids = _ids(rows)
        assert ids.count(body["id"]) == 1
        assert len(ids) == len(set(ids))


def test_managed_listing_appears_once_for_landlord_and_agent(client):
    landlord, landlord_id = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    payload = _payload(title="Managed listing uniqueness flat")
    created = _create(client, landlord, payload).json()
    pid = created["id"]
    published = client.post(
        f"/api/v1/properties/{pid}/publish", headers=_headers(landlord)
    )
    assert published.status_code == 200, published.text

    agreement = client.post(
        "/api/v1/agreements",
        json={
            "property_id": pid,
            "agent_id": agent_id,
            "commission": 10,
            "responsibilities": "Manage enquiries",
        },
        headers=_headers(landlord),
    )
    assert agreement.status_code == 201, agreement.text
    accepted = client.post(
        f"/api/v1/agreements/{agreement.json()['id']}/decision",
        json={"action": "accept", "version": 1},
        headers=_headers(agent),
    )
    assert accepted.status_code == 200, accepted.text

    landlord_mine = client.get("/api/v1/properties/mine", headers=_headers(landlord)).json()
    agent_mine = client.get("/api/v1/properties/mine", headers=_headers(agent)).json()
    agent_alias = client.get("/api/v1/properties?mine=true", headers=_headers(agent)).json()
    public = client.get("/api/v1/properties", params={"area": payload["area"]}).json()

    assert _ids(landlord_mine).count(pid) == 1
    assert _ids(agent_mine).count(pid) == 1
    assert _ids(agent_alias).count(pid) == 1
    assert _ids(public).count(pid) == 1
    assert landlord_id == created["owner_user_id"]
