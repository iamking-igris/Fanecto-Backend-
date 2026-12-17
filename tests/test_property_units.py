"""Unit counts and the remaining listing-wizard fields."""

import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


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
        "title": "Unit-aware two bedroom flat",
        "description": "Near campus",
        "property_type": "flat",
        "state": "Lagos",
        "area": f"Units{uuid.uuid4().hex[:12]}",
        "address_line": "4 Campus Road",
        "latitude": 6.5,
        "longitude": 3.3,
        "rent_amount": 800_000,
        "rent_frequency": "annually",
        "bedrooms": 2,
        "bathrooms": 1,
    }
    payload.update(overrides)
    return payload


def _create(client, token: str, **overrides) -> dict:
    resp = client.post(
        "/api/v1/properties",
        json=_payload(**overrides),
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _publish(client, token: str, property_id: str) -> dict:
    resp = client.post(
        f"/api/v1/properties/{property_id}/publish", headers=_headers(token)
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _rent_and_pay(client, landlord_token: str, student_token: str, student_id: str, property_id: str):
    request = client.post(
        "/api/v1/payments/rent-requests",
        json={
            "property_id": property_id,
            "to_user_id": student_id,
            "annual_rent": 800_000,
            "period_start": "2026-01-01",
            "period_end": "2026-12-31",
            "due_date": "2026-01-15",
        },
        headers=_headers(landlord_token),
    )
    assert request.status_code == 200, request.text
    paid = client.post(
        f"/api/v1/payments/rent-requests/{request.json()['id']}/pay",
        headers=_headers(student_token),
    )
    return paid


def _notes(client, token: str, title: str) -> list[dict]:
    resp = client.get("/api/v1/notifications", headers=_headers(token))
    assert resp.status_code == 200, resp.text
    return [item for item in resp.json() if item["title"] == title]


def test_create_defaults_units_and_leaves_new_fields_empty(client):
    token, _ = _register(client, "landlord")
    prop = _create(client, token)
    assert prop["total_units"] == 1
    assert prop["available_units"] == 1
    assert prop["toilets"] is None
    assert prop["service_charge"] is None
    assert prop["available_from"] is None
    assert prop["furnished"] is None
    assert prop["video_url"] is None

    listed = client.get(f"/api/v1/properties/{prop['id']}", headers=_headers(token))
    assert listed.status_code == 200
    body = listed.json()
    assert body["total_units"] == 1
    assert body["available_units"] == 1


def test_create_persists_listing_fields_and_defaults_available_units(client):
    token, _ = _register(client, "landlord")
    created = _create(
        client,
        token,
        total_units=4,
        toilets=3,
        service_charge=50_000,
        available_from="2026-04-01",
        furnished="semi-furnished",
        video_url="https://example.com/tour.mp4",
    )
    assert created["total_units"] == 4
    # available_units omitted -> every unit is free
    assert created["available_units"] == 4
    assert created["toilets"] == 3
    assert created["service_charge"] == 50_000
    assert created["available_from"] == "2026-04-01"
    assert created["furnished"] == "semi-furnished"
    assert created["video_url"] == "https://example.com/tour.mp4"

    _publish(client, token, created["id"])
    public = client.get("/api/v1/properties", params={"area": created["area"]})
    assert public.status_code == 200
    match = next(item for item in public.json() if item["id"] == created["id"])
    assert match["total_units"] == 4
    assert match["available_units"] == 4
    assert match["toilets"] == 3
    assert match["service_charge"] == 50_000
    assert match["furnished"] == "semi-furnished"
    assert match["video_url"] == "https://example.com/tour.mp4"


def test_patch_updates_units_and_listing_fields(client):
    token, _ = _register(client, "landlord")
    prop = _create(client, token, total_units=2, available_units=2, toilets=1)
    resp = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={
            "total_units": 6,
            "available_units": 5,
            "toilets": 2,
            "service_charge": 12_000,
            "available_from": "2026-06-15",
            "furnished": "unfurnished",
            "video_url": "https://example.com/walkthrough",
        },
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_units"] == 6
    assert body["available_units"] == 5
    assert body["toilets"] == 2
    assert body["service_charge"] == 12_000
    assert body["available_from"] == "2026-06-15"
    assert body["furnished"] == "unfurnished"
    assert body["video_url"] == "https://example.com/walkthrough"
    # Untouched listing fields survive.
    assert body["bedrooms"] == 2
    assert body["rent_amount"] == 800_000
    assert body["status"] == "draft"

    cleared = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={
            "toilets": None,
            "service_charge": None,
            "available_from": None,
            "furnished": None,
            "video_url": "  ",
        },
        headers=_headers(token),
    )
    assert cleared.status_code == 200, cleared.text
    cleared_body = cleared.json()
    assert cleared_body["toilets"] is None
    assert cleared_body["service_charge"] is None
    assert cleared_body["available_from"] is None
    assert cleared_body["furnished"] is None
    assert cleared_body["video_url"] is None
    assert cleared_body["total_units"] == 6
    assert cleared_body["available_units"] == 5


def test_furnished_is_a_three_value_string(client):
    token, _ = _register(client, "landlord")
    created = _create(client, token, furnished=True)
    assert created["furnished"] == "furnished"

    unfurnished = client.patch(
        f"/api/v1/properties/{created['id']}",
        json={"furnished": False},
        headers=_headers(token),
    )
    assert unfurnished.status_code == 200, unfurnished.text
    assert unfurnished.json()["furnished"] == "unfurnished"

    semi = client.patch(
        f"/api/v1/properties/{created['id']}",
        json={"furnished": "semi-furnished"},
        headers=_headers(token),
    )
    assert semi.status_code == 200, semi.text
    assert semi.json()["furnished"] == "semi-furnished"

    invalid = client.post(
        "/api/v1/properties",
        json=_payload(furnished="yes"),
        headers=_headers(token),
    )
    assert invalid.status_code == 422, invalid.text
    invalid_patch = client.patch(
        f"/api/v1/properties/{created['id']}",
        json={"furnished": "partially"},
        headers=_headers(token),
    )
    assert invalid_patch.status_code == 422, invalid_patch.text
    stored = client.get(
        f"/api/v1/properties/{created['id']}", headers=_headers(token)
    ).json()
    assert stored["furnished"] == "semi-furnished"


def test_unit_combinations_are_rejected(client):
    token, _ = _register(client, "landlord")
    too_many = client.post(
        "/api/v1/properties",
        json=_payload(total_units=2, available_units=3),
        headers=_headers(token),
    )
    assert too_many.status_code == 422, too_many.text

    zero_total = client.post(
        "/api/v1/properties",
        json=_payload(total_units=0),
        headers=_headers(token),
    )
    assert zero_total.status_code == 422, zero_total.text

    negative = client.post(
        "/api/v1/properties",
        json=_payload(total_units=2, available_units=-1),
        headers=_headers(token),
    )
    assert negative.status_code == 422, negative.text

    prop = _create(client, token, total_units=4, available_units=2)
    over = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={"available_units": 5},
        headers=_headers(token),
    )
    assert over.status_code == 422, over.text
    shrink = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={"total_units": 1},
        headers=_headers(token),
    )
    assert shrink.status_code == 422, shrink.text
    null_total = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={"total_units": None},
        headers=_headers(token),
    )
    assert null_total.status_code == 422, null_total.text

    unchanged = client.get(
        f"/api/v1/properties/{prop['id']}", headers=_headers(token)
    ).json()
    assert unchanged["total_units"] == 4
    assert unchanged["available_units"] == 2


def test_multi_unit_payment_decrements_until_unlist(client):
    landlord_token, _ = _register(client, "landlord")
    renters = [_register(client, "student") for _ in range(3)]
    prop = _create(client, landlord_token, total_units=3)
    assert prop["available_units"] == 3
    pid = prop["id"]
    area = prop["area"]
    _publish(client, landlord_token, pid)

    def _public() -> bool:
        resp = client.get("/api/v1/properties", params={"area": area})
        assert resp.status_code == 200, resp.text
        return pid in {item["id"] for item in resp.json()}

    expected_available = [2, 1]
    for index, (token, user_id) in enumerate(renters[:2]):
        paid = _rent_and_pay(client, landlord_token, token, user_id, pid)
        assert paid.status_code == 200, paid.text
        body = client.get(
            f"/api/v1/properties/{pid}", headers=_headers(landlord_token)
        ).json()
        assert body["status"] == "published"
        assert body["available_units"] == expected_available[index]
        assert body["rented_by_user_id"] is None
        assert body["rented_at"] is None
        assert _public()
        assert _notes(client, landlord_token, "Your listing is rented") == []

    assert len(_notes(client, landlord_token, "A unit on your listing was rented")) == 2

    last_token, last_id = renters[2]
    paid = _rent_and_pay(client, landlord_token, last_token, last_id, pid)
    assert paid.status_code == 200, paid.text
    body = client.get(
        f"/api/v1/properties/{pid}", headers=_headers(landlord_token)
    ).json()
    assert body["status"] == "rented"
    assert body["available_units"] == 0
    assert body["total_units"] == 3
    assert body["rented_by_user_id"] == last_id
    assert body["rented_at"]
    assert not _public()
    rented_notes = _notes(client, landlord_token, "Your listing is rented")
    assert len(rented_notes) == 1
    assert pid in rented_notes[0]["link"]

    # A further payment cannot rent it out from under the last student.
    extra_token, extra_id = _register(client, "student")
    request = client.post(
        "/api/v1/payments/rent-requests",
        json={
            "property_id": pid,
            "to_user_id": extra_id,
            "annual_rent": 800_000,
            "period_start": "2026-01-01",
            "period_end": "2026-12-31",
            "due_date": "2026-01-15",
        },
        headers=_headers(landlord_token),
    )
    assert request.status_code == 409, request.text

    relisted = _publish(client, landlord_token, pid)
    assert relisted["status"] == "published"
    assert relisted["available_units"] == 3
    assert relisted["rented_by_user_id"] is None
    assert _public()


def test_single_unit_payment_unlists_at_zero(client):
    landlord_token, _ = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    prop = _create(client, landlord_token, total_units=1, available_units=1)
    pid = prop["id"]
    _publish(client, landlord_token, pid)
    paid = _rent_and_pay(client, landlord_token, student_token, student_id, pid)
    assert paid.status_code == 200, paid.text
    body = client.get(
        f"/api/v1/properties/{pid}", headers=_headers(landlord_token)
    ).json()
    assert body["status"] == "rented"
    assert body["available_units"] == 0
    assert body["rented_by_user_id"] == student_id
    assert _notes(client, landlord_token, "A unit on your listing was rented") == []
    assert len(_notes(client, landlord_token, "Your listing is rented")) == 1


def test_payment_rejected_when_no_units_remain(client):
    landlord_token, _ = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    prop = _create(client, landlord_token, total_units=2, available_units=0)
    pid = prop["id"]
    _publish(client, landlord_token, pid)
    request = client.post(
        "/api/v1/payments/rent-requests",
        json={
            "property_id": pid,
            "to_user_id": student_id,
            "annual_rent": 800_000,
            "period_start": "2026-01-01",
            "period_end": "2026-12-31",
            "due_date": "2026-01-15",
        },
        headers=_headers(landlord_token),
    )
    assert request.status_code == 200, request.text
    paid = client.post(
        f"/api/v1/payments/rent-requests/{request.json()['id']}/pay",
        headers=_headers(student_token),
    )
    assert paid.status_code == 409, paid.text
    assert "unit" in paid.json()["error"]["message"].lower()
    body = client.get(
        f"/api/v1/properties/{pid}", headers=_headers(landlord_token)
    ).json()
    assert body["status"] == "published"
    assert body["available_units"] == 0
    assert body["rented_by_user_id"] is None


def test_unit_columns_migration_keeps_existing_rows(tmp_path):
    db_path = tmp_path / "units.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
    env["ENVIRONMENT"] = "development"
    root = Path(__file__).resolve().parents[1]
    alembic = [sys.executable, "-m", "alembic"]

    fresh = subprocess.run(
        [*alembic, "upgrade", "head"],
        cwd=root,
        env={**env, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert fresh.returncode == 0, fresh.stderr

    before = subprocess.run(
        [*alembic, "upgrade", "e8c1d4f02ab3"],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert before.returncode == 0, before.stderr
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        INSERT INTO properties (
            id, owner_user_id, title, property_type, status, state, area,
            rent_amount, rent_frequency, verification_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "prop-existing",
            "user-existing",
            "Old listing",
            "flat",
            "published",
            "Lagos",
            "Yaba",
            500_000,
            "annually",
            "unverified",
            "2026-01-01 00:00:00",
            "2026-01-01 00:00:00",
        ),
    )
    conn.commit()
    conn.close()

    after = subprocess.run(
        [*alembic, "upgrade", "head"],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert after.returncode == 0, after.stderr
    conn = sqlite3.connect(db_path)
    try:
        info = list(conn.execute("PRAGMA table_info(properties)"))
        columns = {row[1]: row for row in info}
        for name in (
            "total_units",
            "available_units",
            "toilets",
            "service_charge",
            "available_from",
            "furnished",
            "video_url",
        ):
            assert name in columns
        assert columns["total_units"][3] == 1  # notnull
        assert columns["available_units"][3] == 1
        assert columns["toilets"][3] == 0
        assert columns["service_charge"][3] == 0
        assert columns["available_from"][3] == 0
        assert columns["furnished"][3] == 0
        assert "BOOL" not in columns["furnished"][2].upper()
        assert "32" in columns["furnished"][2]
        assert columns["video_url"][3] == 0
        assert str(columns["total_units"][4]) in {"1", "'1'"}
        assert str(columns["available_units"][4]) in {"1", "'1'"}
        row = conn.execute(
            """
            SELECT status, rent_amount, total_units, available_units, toilets,
                   service_charge, available_from, furnished, video_url
            FROM properties WHERE id = 'prop-existing'
            """
        ).fetchone()
        assert row == ("published", 500_000, 1, 1, None, None, None, None, None)
    finally:
        conn.close()
