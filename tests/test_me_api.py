"""Tests for PATCH /auth/me, identity verification and extended UserPublic."""

import os
import sqlite3
import uuid

import pytest

from app.core.config import get_settings


def _register(client, role: str, first: str = "Ada", last: str = "Lovelace") -> tuple[str, dict]:
    email = f"{role}-{uuid.uuid4().hex[:12]}@test.fanecto"
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "secret123",
            "first_name": first,
            "last_name": last,
            "role": role,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return data["access_token"], data["user"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _db_exec(sql: str, params: tuple = ()) -> None:
    """Run a raw SQL statement against the test SQLite database.

    The test DB path comes from the same DATABASE_URL conftest sets before
    app import, so this touches only the test database.
    """
    url = os.environ["DATABASE_URL"]
    path = url.split("///", 1)[1]
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def test_me_returns_extended_user_public_fields(client):
    token, user = _register(client, "seeker", first="Chidi", last="Ngweze")
    resp = client.get("/api/v1/auth/me", headers=_auth(token))
    assert resp.status_code == 200
    body = resp.json()
    assert body["first_name"] == "Chidi"
    assert body["last_name"] == "Ngweze"
    assert body["avatar_url"] is None
    assert body["inspector_activated"] is False
    # pre-existing fields still present
    for key in ("id", "email", "role", "display_name", "account_status", "verification_status", "fanecto_verified"):
        assert key in body


def test_register_response_includes_extended_fields(client):
    token, user = _register(client, "landlord", first="Olu", last="Adebayo")
    assert user["first_name"] == "Olu"
    assert user["last_name"] == "Adebayo"
    assert user["avatar_url"] is None
    assert user["inspector_activated"] is False
    # login response too
    resp = client.post(
        "/api/v1/auth/login",
        json={"email": user["email"], "password": "secret123"},
    )
    assert resp.status_code == 200
    assert resp.json()["user"]["first_name"] == "Olu"


def test_avatar_url_computed_from_object_key(client):
    token, user = _register(client, "seeker")
    resp = client.patch(
        "/api/v1/auth/me",
        json={"avatar_object_key": "avatars/pic1.jpg"},
        headers=_auth(token),
    )
    assert resp.status_code == 200
    expected = f"{get_settings().backend_url}/api/v1/files/avatars/pic1.jpg"
    assert resp.json()["avatar_url"] == expected
    # and on a fresh GET
    resp = client.get("/api/v1/auth/me", headers=_auth(token))
    assert resp.json()["avatar_url"] == expected


def test_patch_me_updates_profile(client):
    token, user = _register(client, "seeker")
    resp = client.patch(
        "/api/v1/auth/me",
        json={"first_name": "Zainab", "phone": "+2348011112222"},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["first_name"] == "Zainab"
    assert body["phone"] == "+2348011112222"
    assert body["role"] == "seeker"

    # /me reflects the change
    resp = client.get("/api/v1/auth/me", headers=_auth(token))
    assert resp.json()["first_name"] == "Zainab"
    assert resp.json()["phone"] == "+2348011112222"


def test_patch_me_ignores_privileged_fields(client):
    token, user = _register(client, "seeker")
    resp = client.patch(
        "/api/v1/auth/me",
        json={
            "role": "admin",
            "email": "hacker@example.com",
            "account_status": "suspended",
            "verification_status": "verified",
            "fanecto_verified": True,
            "inspector_activated": True,
            "first_name": "Quiet",
        },
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["role"] == "seeker"  # unchanged despite role: admin in payload
    assert body["email"] == user["email"]
    assert body["account_status"] == "active"
    assert body["verification_status"] == "unverified"
    assert body["fanecto_verified"] is False
    assert body["inspector_activated"] is False
    # the one legit field still applied
    assert body["first_name"] == "Quiet"

    # and /me confirms
    resp = client.get("/api/v1/auth/me", headers=_auth(token))
    assert resp.json()["role"] == "seeker"


def test_patch_me_name_length_validation(client):
    token, _ = _register(client, "seeker")
    resp = client.patch(
        "/api/v1/auth/me", json={"first_name": ""}, headers=_auth(token)
    )
    assert resp.status_code == 422


def test_identity_verification_flow(client):
    token, _ = _register(client, "seeker")

    resp = client.post(
        "/api/v1/auth/me/identity-verification",
        json={"document_label": "national_id"},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["verification_status"] == "pending"

    resp = client.get("/api/v1/auth/me", headers=_auth(token))
    assert resp.json()["verification_status"] == "pending"

    # submitting again while pending is allowed (guard is only for verified)
    resp = client.post("/api/v1/auth/me/identity-verification", headers=_auth(token))
    assert resp.status_code == 200


def test_identity_verification_conflict_when_verified(client):
    token, user = _register(client, "seeker")
    _db_exec(
        "UPDATE users SET verification_status='verified' WHERE email=?",
        (user["email"],),
    )
    resp = client.post(
        "/api/v1/auth/me/identity-verification",
        json={},
        headers=_auth(token),
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["message"] == "Already verified"


def test_admin_endpoints_serve_extended_user_public(client):
    # promote a user to admin directly in the DB (public register rejects admin)
    token, user = _register(client, "seeker")
    _db_exec("UPDATE users SET role='admin' WHERE email=?", (user["email"],))
    admin_headers = _auth(token)

    # a second user to inspect
    _, target = _register(client, "inspector")

    resp = client.get("/api/v1/admin/users", headers=admin_headers)
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert any(r["id"] == target["id"] for r in rows)
    for r in rows:
        assert "first_name" in r
        assert "last_name" in r
        assert "phone" in r
        assert "avatar_url" in r
        assert "inspector_activated" in r

    # status endpoint
    resp = client.post(
        f"/api/v1/admin/users/{target['id']}/status",
        json={"status": "active"},
        headers=admin_headers,
    )
    assert resp.status_code == 200
    assert "avatar_url" in resp.json()

    # inspector activation
    resp = client.post(
        f"/api/v1/admin/inspectors/{target['id']}/activate",
        headers=admin_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["inspector_activated"] is True
    assert body["verification_status"] == "verified"
    assert "avatar_url" in body


def test_patch_me_requires_auth(client):
    resp = client.patch("/api/v1/auth/me", json={"first_name": "X"})
    assert resp.status_code == 401
