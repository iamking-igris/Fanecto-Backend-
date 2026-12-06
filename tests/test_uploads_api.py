import uuid
from urllib.parse import urlparse

from app.core.config import get_settings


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


def test_avatar_upload_roundtrip_and_public_read(client):
    token, user_id = _register(client, "landlord")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "avatar", "content_type": "image/png"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    key = data["object_key"]
    assert key.startswith(f"avatar/{user_id}/")

    # upload_url is a full backend URL — use its path against the test server
    path = urlparse(data["upload_url"]).path
    assert path == f"/api/v1/uploads/local/{key}"

    body = b"\x89PNG\r\n\x1a\n test-image-bytes"
    resp = client.put(
        path,
        content=body,
        headers={
            **_headers(token),
            "Content-Type": "image/png",
            "X-Max-Bytes": "1000000",
        },
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["object_key"] == key
    assert payload["url"] == f"{get_settings().backend_url}/api/v1/files/{key}"

    # avatar purpose is public — read back with no auth
    resp = client.get(f"/api/v1/files/{key}")
    assert resp.status_code == 200
    assert resp.content == body


def test_oversize_upload_rejected(client):
    token, user_id = _register(client, "landlord")
    key = f"avatar/{user_id}/{uuid.uuid4()}"
    # header-declared limit exceeded
    resp = client.put(
        f"/api/v1/uploads/local/{key}",
        content=b"x" * 2048,
        headers={**_headers(token), "X-Max-Bytes": "1024"},
    )
    assert resp.status_code in (400, 422)
    # default limit (5_000_000) exceeded when no header is sent
    resp = client.put(
        f"/api/v1/uploads/local/{key}",
        content=b"x" * (5_000_001),
        headers=_headers(token),
    )
    assert resp.status_code in (400, 422)


def test_foreign_user_key_upload_forbidden(client):
    token_a, _ = _register(client, "landlord")
    _, user_id_b = _register(client, "landlord")
    key = f"avatar/{user_id_b}/{uuid.uuid4()}"
    resp = client.put(
        f"/api/v1/uploads/local/{key}", content=b"nope", headers=_headers(token_a)
    )
    assert resp.status_code == 403


def test_invalid_purpose_upload_rejected(client):
    token, user_id = _register(client, "landlord")
    key = f"malware/{user_id}/{uuid.uuid4()}"
    resp = client.put(
        f"/api/v1/uploads/local/{key}", content=b"evil", headers=_headers(token)
    )
    assert resp.status_code == 422


def test_private_id_document_access_control(client):
    owner_token, _ = _register(client, "student")
    other_token, _ = _register(client, "student")

    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "id_document", "content_type": "application/pdf"},
        headers=_headers(owner_token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    key = data["object_key"]
    assert key.startswith("id_document/")

    path = urlparse(data["upload_url"]).path
    resp = client.put(path, content=b"secret-doc-bytes", headers=_headers(owner_token))
    assert resp.status_code == 200, resp.text

    # no token → 401
    resp = client.get(f"/api/v1/files/{key}")
    assert resp.status_code in (401, 403)

    # owner → 200 with the stored bytes
    resp = client.get(f"/api/v1/files/{key}", headers=_headers(owner_token))
    assert resp.status_code == 200
    assert resp.content == b"secret-doc-bytes"

    # another user → 403
    resp = client.get(f"/api/v1/files/{key}", headers=_headers(other_token))
    assert resp.status_code == 403
