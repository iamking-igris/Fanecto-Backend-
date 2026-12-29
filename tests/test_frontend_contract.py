"""Frontend persistence contract: profile, chat read state, roommate listings, audit logs."""

import os
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path

from app.integrations.storage.factory import stored_object_url
from app.integrations.storage.purposes import make_object_key


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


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


def _db_exec(sql: str, params: tuple = ()) -> None:
    url = os.environ["DATABASE_URL"]
    path = url.split("///", 1)[1]
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def test_a1_profile_fields_round_trip_and_clear(client):
    token, user = _register(client, "seeker")
    for key in ("bio", "school", "campus", "area", "city"):
        assert user[key] is None

    resp = client.patch(
        "/api/v1/auth/me",
        json={
            "bio": "Looking for a quiet flat",
            "school": "University of Lagos",
            "campus": "Akoka",
            "area": "Yaba",
            "city": "Lagos",
            "first_name": "Ada",
        },
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["bio"] == "Looking for a quiet flat"
    assert body["school"] == "University of Lagos"
    assert body["campus"] == "Akoka"
    assert body["area"] == "Yaba"
    assert body["city"] == "Lagos"
    assert body["first_name"] == "Ada"
    assert "identity_document_object_key" not in body

    # Omitted fields stay. Blank and explicit null clear.
    resp = client.patch(
        "/api/v1/auth/me",
        json={"bio": "   ", "school": "", "campus": None},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["bio"] is None
    assert body["school"] is None
    assert body["campus"] is None
    assert body["area"] == "Yaba"
    assert body["city"] == "Lagos"

    resp = client.get("/api/v1/auth/me", headers=_auth(token))
    assert resp.status_code == 200
    assert resp.json()["city"] == "Lagos"
    assert resp.json()["bio"] is None

    login = client.post(
        "/api/v1/auth/login",
        json={"email": user["email"], "password": "secret123"},
    )
    assert login.status_code == 200
    assert login.json()["user"]["area"] == "Yaba"
    assert login.json()["user"]["school"] is None


def test_a1_profile_field_length_limits(client):
    token, _ = _register(client, "seeker")
    resp = client.patch(
        "/api/v1/auth/me",
        json={"bio": "x" * 1000, "area": "Yaba"},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["bio"] == "x" * 1000

    resp = client.patch(
        "/api/v1/auth/me",
        json={"bio": "y" * 1001},
        headers=_auth(token),
    )
    assert resp.status_code == 422
    resp = client.get("/api/v1/auth/me", headers=_auth(token))
    assert resp.json()["bio"] == "x" * 1000
    assert resp.json()["area"] == "Yaba"

    assert client.patch(
        "/api/v1/auth/me", json={"school": "s" * 201}, headers=_auth(token)
    ).status_code == 422
    assert client.patch(
        "/api/v1/auth/me", json={"campus": "c" * 201}, headers=_auth(token)
    ).status_code == 422
    assert client.patch(
        "/api/v1/auth/me", json={"area": "a" * 129}, headers=_auth(token)
    ).status_code == 422
    assert client.patch(
        "/api/v1/auth/me", json={"city": "c" * 129}, headers=_auth(token)
    ).status_code == 422


def test_a2_inspector_fee_range(client):
    token, user = _register(client, "inspector")
    assert user["inspector_fee_min"] is None
    assert user["inspector_fee_max"] is None

    resp = client.patch(
        "/api/v1/auth/me",
        json={"inspector_fee_min": 5_000, "inspector_fee_max": 15_000},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["inspector_fee_min"] == 5_000
    assert resp.json()["inspector_fee_max"] == 15_000

    resp = client.patch(
        "/api/v1/auth/me",
        json={"inspector_fee_min": 20_000},
        headers=_auth(token),
    )
    assert resp.status_code == 422
    assert "inspector_fee_min" in resp.json()["error"]["message"]
    current = client.get("/api/v1/auth/me", headers=_auth(token)).json()
    assert current["inspector_fee_min"] == 5_000
    assert current["inspector_fee_max"] == 15_000

    resp = client.patch(
        "/api/v1/auth/me",
        json={"inspector_fee_min": 0, "inspector_fee_max": 0},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text

    resp = client.patch(
        "/api/v1/auth/me",
        json={"inspector_fee_max": None, "inspector_fee_min": 8_000},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["inspector_fee_min"] == 8_000
    assert resp.json()["inspector_fee_max"] is None

    assert client.patch(
        "/api/v1/auth/me", json={"inspector_fee_min": -1}, headers=_auth(token)
    ).status_code == 422
    assert client.get("/api/v1/auth/me", headers=_auth(token)).json()["inspector_fee_min"] == 8_000


def test_a3_user_public_includes_created_at(client):
    token, user = _register(client, "landlord")
    created = _iso(user["created_at"])
    assert created.year >= 2026

    me = client.get("/api/v1/auth/me", headers=_auth(token))
    assert me.status_code == 200
    assert _iso(me.json()["created_at"]) == created

    login = client.post(
        "/api/v1/auth/login",
        json={"email": user["email"], "password": "secret123"},
    )
    assert _iso(login.json()["user"]["created_at"]) == created


def _publish_listing(client, token: str) -> str:
    resp = client.post(
        "/api/v1/properties",
        json={
            "title": "Chat-ready studio",
            "description": "Ask before you inspect",
            "property_type": "studio",
            "state": "Lagos",
            "area": f"Chat{uuid.uuid4().hex[:12]}",
            "address_line": "9 Inquiry Lane",
            "latitude": 6.45,
            "longitude": 3.4,
            "rent_amount": 400_000,
            "rent_frequency": "annually",
            "bedrooms": 1,
            "bathrooms": 1,
        },
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    property_id = resp.json()["id"]
    published = client.post(
        f"/api/v1/properties/{property_id}/publish", headers=_auth(token)
    )
    assert published.status_code == 200, published.text
    return property_id


def _open_chat(client, token: str, property_id: str, body: str | None = None) -> dict:
    payload: dict = {"property_id": property_id}
    if body is not None:
        payload["body"] = body
    resp = client.post(
        "/api/v1/messages/conversations", json=payload, headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _thread(client, token: str, conversation_id: str) -> dict:
    resp = client.get("/api/v1/messages/conversations", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    rows = [row for row in resp.json() if row["id"] == conversation_id]
    assert len(rows) == 1
    return rows[0]


def test_a7_conversation_read_and_unread_counts(client):
    landlord_token, _ = _register(client, "landlord")
    student_token, _student_id = _register(client, "student")
    other_token, _ = _register(client, "seeker")
    property_id = _publish_listing(client, landlord_token)
    other_property = _publish_listing(client, landlord_token)

    opened = _open_chat(client, student_token, property_id, body="Is it free?")
    conversation_id = opened["id"]
    assert opened["unread_count"] == 0
    assert opened["last_read_at"] is None
    assert "participant_ids" in opened

    # The student's own greeting is not unread for them. It is unread for the landlord.
    assert _thread(client, student_token, conversation_id)["unread_count"] == 0
    assert _thread(client, landlord_token, conversation_id)["unread_count"] == 1
    assert _thread(client, landlord_token, conversation_id)["last_read_at"] is None

    reply = client.post(
        f"/api/v1/messages/conversations/{conversation_id}",
        json={"body": "Yes, it is free."},
        headers=_auth(landlord_token),
    )
    assert reply.status_code == 200, reply.text
    assert _thread(client, student_token, conversation_id)["unread_count"] == 1

    marked = client.post(
        f"/api/v1/messages/conversations/{conversation_id}/read",
        headers=_auth(student_token),
    )
    assert marked.status_code == 200, marked.text
    read_body = marked.json()
    assert read_body["conversation_id"] == conversation_id
    assert _iso(read_body["last_read_at"])
    student_thread = _thread(client, student_token, conversation_id)
    assert student_thread["unread_count"] == 0
    assert student_thread["last_read_at"] == read_body["last_read_at"]
    # The landlord's cursor is independent.
    assert _thread(client, landlord_token, conversation_id)["last_read_at"] is None
    assert _thread(client, landlord_token, conversation_id)["unread_count"] == 1

    landlord_read = client.post(
        f"/api/v1/messages/conversations/{conversation_id}/read",
        headers=_auth(landlord_token),
    )
    assert landlord_read.status_code == 200, landlord_read.text
    assert _thread(client, landlord_token, conversation_id)["unread_count"] == 0

    later = client.post(
        f"/api/v1/messages/conversations/{conversation_id}",
        json={"body": "Can I visit Saturday?"},
        headers=_auth(student_token),
    )
    assert later.status_code == 200, later.text
    _db_exec(
        "UPDATE messages SET created_at = ? WHERE id = ?",
        ("2099-01-01 00:00:00", later.json()["id"]),
    )
    assert _thread(client, landlord_token, conversation_id)["unread_count"] == 1
    assert _thread(client, student_token, conversation_id)["unread_count"] == 0

    # A second thread's unread count does not leak into the first.
    other = _open_chat(client, other_token, other_property, body="Second thread")
    assert _thread(client, landlord_token, other["id"])["unread_count"] == 1
    assert _thread(client, landlord_token, conversation_id)["unread_count"] == 1


def test_a7_conversation_read_auth(client):
    landlord_token, _ = _register(client, "landlord")
    student_token, _ = _register(client, "student")
    stranger_token, _ = _register(client, "student")
    property_id = _publish_listing(client, landlord_token)
    opened = _open_chat(client, student_token, property_id, body="Hello")

    missing = client.post(
        f"/api/v1/messages/conversations/{uuid.uuid4()}/read",
        headers=_auth(student_token),
    )
    assert missing.status_code == 404

    forbidden = client.post(
        f"/api/v1/messages/conversations/{opened['id']}/read",
        headers=_auth(stranger_token),
    )
    assert forbidden.status_code == 403

    anonymous = client.post(f"/api/v1/messages/conversations/{opened['id']}/read")
    assert anonymous.status_code == 401


def test_a8_and_a9_roommate_listing_fields_and_patch(client):
    token, user = _register(client, "student", first="Chi", last="Oma")
    other_token, _ = _register(client, "seeker")
    avatar_key = "avatars/pic1.jpg"
    avatar = client.patch(
        "/api/v1/auth/me",
        json={"avatar_object_key": avatar_key},
        headers=_auth(token),
    )
    assert avatar.status_code == 200, avatar.text
    expected_avatar = stored_object_url(avatar_key)

    images = [
        "https://cdn.example/roommates/one.jpg",
        "https://cdn.example/roommates/two.jpg",
    ]
    created = client.post(
        "/api/v1/roommates/listings",
        json={
            "title": "Roommate near campus",
            "location": "Yaba",
            "contribution_ngn": 40_000,
            "description": "Shared kitchen",
            "gender_preference": "any",
            "school": "University of Lagos",
            "campus": "Akoka",
            "preferred_area": "Yaba",
            "housing_type": "self-contained",
            "gender": "female",
            "age": 21,
            "occupation": "student",
            "level": "300",
            "images": images,
        },
        headers=_auth(token),
    )
    assert created.status_code == 200, created.text
    listing = created.json()
    listing_id = listing["id"]
    assert listing["school"] == "University of Lagos"
    assert listing["campus"] == "Akoka"
    assert listing["preferred_area"] == "Yaba"
    assert listing["housing_type"] == "self-contained"
    assert listing["gender"] == "female"
    assert listing["gender_preference"] == "any"
    assert listing["age"] == 21
    assert listing["occupation"] == "student"
    assert listing["level"] == "300"
    assert listing["images"] == images
    assert listing["creator_avatar_url"] == expected_avatar
    assert listing["display_name"] == user["display_name"]
    assert listing["status"] == "active"

    public = client.get("/api/v1/roommates/listings")
    assert public.status_code == 200
    public_row = next(row for row in public.json() if row["id"] == listing_id)
    assert public_row["creator_avatar_url"] == expected_avatar
    assert public_row["images"] == images

    patched = client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"occupation": "intern", "age": 22},
        headers=_auth(token),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["occupation"] == "intern"
    assert patched.json()["age"] == 22
    assert patched.json()["school"] == "University of Lagos"
    assert patched.json()["title"] == "Roommate near campus"

    cleared = client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"school": None, "campus": "", "images": None},
        headers=_auth(token),
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["school"] is None
    assert cleared.json()["campus"] is None
    assert cleared.json()["images"] is None
    assert cleared.json()["preferred_area"] == "Yaba"

    paused = client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"status": "paused"},
        headers=_auth(token),
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["status"] == "paused"
    assert listing_id not in {row["id"] for row in client.get("/api/v1/roommates/listings").json()}

    mine = client.get("/api/v1/roommates/listings?mine=true", headers=_auth(token))
    assert mine.status_code == 200, mine.text
    mine_row = next(row for row in mine.json() if row["id"] == listing_id)
    assert mine_row["status"] == "paused"
    assert mine_row["creator_avatar_url"] == expected_avatar

    other_mine = client.get("/api/v1/roommates/listings?mine=true", headers=_auth(other_token))
    assert other_mine.status_code == 200
    assert listing_id not in {row["id"] for row in other_mine.json()}
    assert client.get("/api/v1/roommates/listings?mine=true").status_code == 401

    forbidden = client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"status": "active"},
        headers=_auth(other_token),
    )
    assert forbidden.status_code == 403
    missing = client.patch(
        f"/api/v1/roommates/listings/{uuid.uuid4()}",
        json={"title": "Nope"},
        headers=_auth(token),
    )
    assert missing.status_code == 404

    assert client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"status": "archived"},
        headers=_auth(token),
    ).status_code == 422
    assert client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"age": 15},
        headers=_auth(token),
    ).status_code == 422
    assert client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"age": 101},
        headers=_auth(token),
    ).status_code == 422
    assert client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"images": [f"https://cdn.example/{i}.jpg" for i in range(9)]},
        headers=_auth(token),
    ).status_code == 422
    long_url = "https://cdn.example/" + ("a" * 2048)
    assert client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"images": [long_url]},
        headers=_auth(token),
    ).status_code == 422

    still = client.get("/api/v1/roommates/listings?mine=true", headers=_auth(token)).json()
    still_row = next(row for row in still if row["id"] == listing_id)
    assert still_row["status"] == "paused"
    assert still_row["age"] == 22

    closed = client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"status": "closed", "age": 16, "images": images[:1]},
        headers=_auth(token),
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["status"] == "closed"
    assert closed.json()["age"] == 16
    assert closed.json()["images"] == images[:1]
    assert listing_id not in {row["id"] for row in client.get("/api/v1/roommates/listings").json()}

    reopened = client.patch(
        f"/api/v1/roommates/listings/{listing_id}",
        json={"status": "active"},
        headers=_auth(token),
    )
    assert reopened.status_code == 200, reopened.text
    assert listing_id in {row["id"] for row in client.get("/api/v1/roommates/listings").json()}


def test_a10_identity_document(client):
    token, user = _register(client, "seeker")
    _, other = _register(client, "student")
    assert user["identity_document_label"] is None
    assert user["identity_document_on_file"] is False
    assert "identity_document_object_key" not in user

    label_only = client.post(
        "/api/v1/auth/me/identity-verification",
        json={"document_label": "National ID"},
        headers=_auth(token),
    )
    assert label_only.status_code == 200, label_only.text
    assert label_only.json()["verification_status"] == "pending"
    assert label_only.json()["identity_document_label"] == "National ID"
    assert label_only.json()["identity_document_on_file"] is False
    assert "identity_document_object_key" not in label_only.json()

    bad = client.post(
        "/api/v1/auth/me/identity-verification",
        json={"document_object_key": "not-a-key"},
        headers=_auth(token),
    )
    assert bad.status_code == 422
    wrong_purpose = make_object_key("avatar", user["id"], "image/jpeg")
    purpose = client.post(
        "/api/v1/auth/me/identity-verification",
        json={"document_object_key": wrong_purpose},
        headers=_auth(token),
    )
    assert purpose.status_code == 422
    foreign = make_object_key("id_document", other["id"], "application/pdf")
    owned = client.post(
        "/api/v1/auth/me/identity-verification",
        json={"document_object_key": foreign},
        headers=_auth(token),
    )
    assert owned.status_code == 403
    current = client.get("/api/v1/auth/me", headers=_auth(token)).json()
    assert current["identity_document_on_file"] is False
    assert current["identity_document_label"] == "National ID"

    key = make_object_key("id_document", user["id"], "application/pdf")
    stored = client.post(
        "/api/v1/auth/me/identity-verification",
        json={"document_object_key": key, "document_label": "International passport"},
        headers=_auth(token),
    )
    assert stored.status_code == 200, stored.text
    body = stored.json()
    assert body["identity_document_label"] == "International passport"
    assert body["identity_document_on_file"] is True
    assert "identity_document_object_key" not in body
    assert key not in stored.text

    # A later call that omits the key keeps it on file.
    again = client.post(
        "/api/v1/auth/me/identity-verification",
        json={"document_label": "International passport"},
        headers=_auth(token),
    )
    assert again.status_code == 200, again.text
    assert again.json()["identity_document_on_file"] is True

    cleared = client.post(
        "/api/v1/auth/me/identity-verification",
        json={"document_object_key": None},
        headers=_auth(token),
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["identity_document_on_file"] is False
    assert cleared.json()["identity_document_label"] == "International passport"

    key = make_object_key("id_document", user["id"], "image/png")
    restored = client.post(
        "/api/v1/auth/me/identity-verification",
        json={"document_object_key": key},
        headers=_auth(token),
    )
    assert restored.status_code == 200, restored.text

    _db_exec("UPDATE users SET role='admin' WHERE email=?", (user["email"],))
    admin_rows = client.get("/api/v1/admin/users", headers=_auth(token))
    assert admin_rows.status_code == 200, admin_rows.text
    admin_user = next(row for row in admin_rows.json() if row["id"] == user["id"])
    assert admin_user["identity_document_object_key"] == key
    assert admin_user["identity_document_on_file"] is True
    assert admin_user["created_at"]
    assert "bio" in admin_user

    public = client.get("/api/v1/auth/me", headers=_auth(token)).json()
    assert "identity_document_object_key" not in public
    assert public["identity_document_on_file"] is True


def test_a11_password_change(client):
    token, user = _register(client, "seeker")
    anonymous = client.post(
        "/api/v1/auth/password/change",
        json={"current_password": "secret123", "new_password": "newpass1"},
    )
    assert anonymous.status_code == 401

    short = client.post(
        "/api/v1/auth/password/change",
        json={"current_password": "secret123", "new_password": "short"},
        headers=_auth(token),
    )
    assert short.status_code == 422

    wrong = client.post(
        "/api/v1/auth/password/change",
        json={"current_password": "not-the-password", "new_password": "newpass1"},
        headers=_auth(token),
    )
    assert wrong.status_code == 400
    assert wrong.json()["error"]["message"] == "Current password is incorrect"
    still = client.post(
        "/api/v1/auth/login",
        json={"email": user["email"], "password": "secret123"},
    )
    assert still.status_code == 200

    changed = client.post(
        "/api/v1/auth/password/change",
        json={"current_password": "secret123", "new_password": "newpass1"},
        headers=_auth(token),
    )
    assert changed.status_code == 200, changed.text
    assert changed.json() == {"ok": True}

    old = client.post(
        "/api/v1/auth/login",
        json={"email": user["email"], "password": "secret123"},
    )
    assert old.status_code == 401
    new = client.post(
        "/api/v1/auth/login",
        json={"email": user["email"], "password": "newpass1"},
    )
    assert new.status_code == 200, new.text

    _db_exec("UPDATE users SET password_hash=NULL WHERE email=?", (user["email"],))
    # The existing token still authenticates; there is no password to check.
    missing_hash = client.post(
        "/api/v1/auth/password/change",
        json={"current_password": "newpass1", "new_password": "another1"},
        headers=_auth(token),
    )
    assert missing_hash.status_code == 400
    assert missing_hash.json()["error"]["message"] == "Current password is incorrect"


def test_a12_admin_audit_logs(client):
    token, admin = _register(client, "seeker")
    _, target = _register(client, "student")
    denied = client.get("/api/v1/admin/audit-logs", headers=_auth(token))
    assert denied.status_code == 403
    assert client.get("/api/v1/admin/audit-logs").status_code == 401

    _db_exec("UPDATE users SET role='admin' WHERE email=?", (admin["email"],))
    _db_exec(
        """
        INSERT INTO audit_logs (id, actor_id, action, target, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("audit-older", admin["id"], "user.status.suspended", target["id"], "spam", "2026-01-01 00:00:00"),
    )
    _db_exec(
        """
        INSERT INTO audit_logs (id, actor_id, action, target, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("audit-newer", admin["id"], "user.verification", target["id"], None, "2026-06-01 00:00:00"),
    )

    resp = client.get("/api/v1/admin/audit-logs?limit=1", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    page = resp.json()
    assert len(page) == 1

    full = client.get("/api/v1/admin/audit-logs", headers=_auth(token))
    assert full.status_code == 200, full.text
    rows = full.json()
    newest = next(row for row in rows if row["id"] == "audit-newer")
    assert newest["actor_id"] == admin["id"]
    assert newest["action"] == "user.verification"
    assert newest["target"] == target["id"]
    assert newest["reason"] is None
    assert _iso(newest["created_at"])
    assert "actor_user_id" not in newest
    assert "details" not in newest
    ids = [row["id"] for row in rows]
    assert ids.index("audit-newer") < ids.index("audit-older")

    changed = client.post(
        f"/api/v1/admin/users/{target['id']}/status",
        json={"status": "suspended", "reason": "chargeback"},
        headers=_auth(token),
    )
    assert changed.status_code == 200, changed.text
    logs = client.get("/api/v1/admin/audit-logs", headers=_auth(token)).json()
    latest = next(
        row for row in logs
        if row["action"] == "user.status.suspended" and row["target"] == target["id"] and row["reason"] == "chargeback"
    )
    assert latest["actor_id"] == admin["id"]
    assert latest["target"] == target["id"]
    assert latest["reason"] == "chargeback"
    assert "id" in latest and "created_at" in latest

    assert client.get("/api/v1/admin/audit-logs?limit=501", headers=_auth(token)).status_code == 422
    assert client.get("/api/v1/admin/audit-logs?limit=0", headers=_auth(token)).status_code == 422
    assert client.get("/api/v1/admin/audit-logs?limit=500", headers=_auth(token)).status_code == 200


def test_profile_and_roommate_migration_keeps_existing_rows(tmp_path):
    db_path = tmp_path / "mig.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
    env["ENVIRONMENT"] = "development"
    root = Path(__file__).resolve().parents[1]
    alembic = [sys.executable, "-m", "alembic"]
    before = subprocess.run(
        [*alembic, "upgrade", "f6b3d2a91c48"],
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
        INSERT INTO users (
            id, email, role, account_status, display_name, verification_status,
            inspector_activated, fanecto_verified, inspector_fee_min, inspector_fee_max,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "user-existing",
            "old@example.com",
            "seeker",
            "active",
            "Old User",
            "unverified",
            0,
            0,
            4_000,
            9_000,
            "2026-01-01 00:00:00",
            "2026-01-01 00:00:00",
        ),
    )
    conn.execute(
        """
        INSERT INTO roommate_listings (
            id, creator_id, title, location, contribution_ngn, roommates_wanted,
            status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "listing-existing",
            "user-existing",
            "Old room",
            "Yaba",
            10_000,
            1,
            "active",
            "2026-01-01 00:00:00",
            "2026-01-01 00:00:00",
        ),
    )
    conn.execute("INSERT INTO conversations (id, context, restricted, created_at) VALUES ('chat-existing', 'rental', 0, '2026-01-01 00:00:00')")
    conn.execute("INSERT INTO messages (id, conversation_id, sender_id, body, kind, created_at) VALUES ('message-existing', 'chat-existing', 'user-existing', 'Original text', 'text', '2026-01-01 00:00:00')")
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
        user_columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        assert {
            "bio",
            "school",
            "campus",
            "area",
            "city",
            "identity_document_object_key",
            "identity_document_label",
        } <= user_columns
        user = conn.execute(
            """
            SELECT email, display_name, inspector_fee_min, inspector_fee_max,
                   bio, school, identity_document_object_key
            FROM users WHERE id = 'user-existing'
            """
        ).fetchone()
        assert user == ("old@example.com", "Old User", 4_000, 9_000, None, None, None)

        listing_columns = {row[1] for row in conn.execute("PRAGMA table_info(roommate_listings)")}
        assert {
            "school",
            "campus",
            "preferred_area",
            "housing_type",
            "gender",
            "age",
            "occupation",
            "level",
            "images",
        } <= listing_columns
        listing = conn.execute(
            """
            SELECT title, status, contribution_ngn, school, age, images
            FROM roommate_listings WHERE id = 'listing-existing'
            """
        ).fetchone()
        assert listing == ("Old room", "active", 10_000, None, None, None)
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        assert version == ("f7a8c1d2e390",)
        # No completion is backfilled for existing accounts.
        assert conn.execute("SELECT COUNT(*) FROM journey_guide_progress").fetchone() == (0,)
        assert {"service_areas", "agent_availability", "agent_availability_updated_at"} <= user_columns
        assert {"suspended_until", "status_reason"} <= user_columns
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "property_create_idempotency" in tables
        inspection_columns = {row[1] for row in conn.execute("PRAGMA table_info(inspections)")}
        assert {
            "suggested_scheduled_at",
            "suggested_by_user_id",
            "suggested_by_role",
            "suggested_note",
            "reschedule_status",
        } <= inspection_columns
        assert conn.execute("SELECT body FROM messages WHERE id = 'message-existing'").fetchone() == ("Original text",)
        for table in ("message_likes", "message_replies", "conversation_pins"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
    finally:
        conn.close()
