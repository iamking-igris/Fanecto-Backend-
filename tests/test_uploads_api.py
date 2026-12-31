import uuid
from urllib.parse import urlparse

import pytest

from app.core.config import get_settings
from app.integrations.storage.local import download_signature, object_path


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
    assert data["key"] == key
    assert data["provider"] == "local"
    assert data["method"] == "PUT"
    assert key.startswith(f"avatar/{user_id}/")
    assert key.endswith(".png")
    assert data["required_headers"] == data["headers"]
    assert data["headers"]["Content-Type"] == "image/png"
    assert data["max_bytes"] == 10 * 1024 * 1024
    assert data["expires_in_seconds"] == 900
    assert data["public"] is True
    assert data["public_url"] == f"{get_settings().backend_url}/api/v1/files/{key}"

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
    owner_token, _ = _register(client, "landlord")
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
    assert key.endswith(".pdf")
    assert data["public_url"] is None
    assert data["public"] is False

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


_MB = 1024 * 1024


@pytest.mark.parametrize(
    ("purpose", "content_type", "max_bytes", "public", "extension"),
    [
        ("property_image", "image/jpeg", 10 * _MB, True, ".jpg"),
        ("property_video", "video/mp4", 100 * _MB, True, ".mp4"),
        ("avatar", "image/png", 10 * _MB, True, ".png"),
        ("roommate_photo", "image/webp", 10 * _MB, True, ".webp"),
        ("id_document", "application/pdf", 20 * _MB, False, ".pdf"),
        ("inspection_photo", "image/jpeg", 10 * _MB, False, ".jpg"),
        ("inspection_video", "video/mp4", 100 * _MB, False, ".mp4"),
        ("chat_attachment", "audio/mpeg", 25 * _MB, False, ".mp3"),
    ],
)
def test_presign_purpose_limits(client, purpose, content_type, max_bytes, public, extension):
    token, user_id = _register(client, "landlord")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={
            "purpose": purpose,
            "content_type": content_type,
            "filename": "../../etc/passwd.png",
            "max_bytes": 50 * _MB,
        },
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["provider"] == "local"
    assert data["method"] == "PUT"
    assert data["max_bytes"] == max_bytes
    assert data["public"] is public
    assert data["key"] == data["object_key"]
    assert data["key"].startswith(f"{purpose}/{user_id}/")
    assert data["key"].endswith(extension)
    assert "passwd" not in data["key"]
    assert data["required_headers"]["Content-Type"] == content_type
    if public:
        assert data["public_url"] == f"{get_settings().backend_url}/api/v1/files/{data['key']}"
    else:
        assert data["public_url"] is None


@pytest.mark.parametrize(
    ("purpose", "content_type"),
    [
        ("avatar", "image/gif"),
        ("avatar", "image/svg+xml"),
        ("id_document", "video/mp4"),
        ("inspection_video", "image/jpeg"),
        ("property_video", "image/jpeg"),
        ("chat_attachment", "application/zip"),
        ("not_a_purpose", "image/jpeg"),
    ],
)
def test_presign_rejects_disallowed_type_or_purpose(client, purpose, content_type):
    token, _ = _register(client, "landlord")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": purpose, "content_type": content_type},
        headers=_headers(token),
    )
    assert resp.status_code == 422


def test_presign_accepts_content_type_parameters(client):
    token, _ = _register(client, "landlord")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "avatar", "content_type": "image/jpeg; charset=binary"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["headers"]["Content-Type"] == "image/jpeg"
    assert resp.json()["key"].endswith(".jpg")


def test_presign_requires_auth(client):
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "avatar", "content_type": "image/jpeg"},
    )
    assert resp.status_code == 401


def test_local_put_header_cannot_raise_purpose_cap(client):
    token, user_id = _register(client, "landlord")
    key = f"avatar/{user_id}/{uuid.uuid4()}.jpg"
    resp = client.put(
        f"/api/v1/uploads/local/{key}",
        content=b"x" * (10 * _MB + 1),
        headers={**_headers(token), "Content-Type": "image/jpeg", "X-Max-Bytes": str(20 * _MB)},
    )
    assert resp.status_code == 422


def test_local_complete_roundtrip(client):
    token, user_id = _register(client, "landlord")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "avatar", "content_type": "image/png"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    key = data["key"]
    body = b"\x89PNG\r\n\x1a\nhello"
    path = urlparse(data["upload_url"]).path
    resp = client.put(
        path,
        content=body,
        headers={**_headers(token), **data["required_headers"]},
    )
    assert resp.status_code == 200, resp.text

    resp = client.post(
        "/api/v1/uploads/complete",
        json={"object_key": key, "purpose": "avatar"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    done = resp.json()
    assert done["provider"] == "local"
    assert done["key"] == key
    assert done["object_key"] == key
    assert done["content_type"] == "image/png"
    assert done["size_bytes"] == len(body)
    assert done["public"] is True
    assert done["public_url"] == f"{get_settings().backend_url}/api/v1/files/{key}"
    assert done["expires_in_seconds"] is None


def test_local_complete_rejects_missing_wrong_owner_and_type(client):
    owner, owner_id = _register(client, "landlord")
    other, _ = _register(client, "student")
    key = f"id_document/{owner_id}/{uuid.uuid4()}.pdf"

    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "id_document"},
        headers=_headers(owner),
    )
    assert resp.status_code == 404

    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "avatar"},
        headers=_headers(owner),
    )
    assert resp.status_code == 422

    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "id_document"},
        headers=_headers(other),
    )
    assert resp.status_code == 403

    resp = client.put(
        f"/api/v1/uploads/local/{key}",
        content=b"%PDF-1.4",
        headers={**_headers(owner), "Content-Type": "text/plain"},
    )
    assert resp.status_code == 200, resp.text
    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "id_document"},
        headers=_headers(owner),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_error"


def test_local_complete_rejects_over_purpose_size(client):
    from app.integrations.storage.local import save_local_upload

    token, user_id = _register(client, "landlord")
    key = f"avatar/{user_id}/{uuid.uuid4()}.jpg"
    save_local_upload(key, b"x", "image/jpeg")
    with object_path(key).open("r+b") as handle:
        handle.seek(10 * _MB)
        handle.write(b"x")

    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "avatar"},
        headers=_headers(token),
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["details"]["max_bytes"] == 10 * _MB


def test_local_private_url_is_signed_and_authorized(client):
    owner, owner_id = _register(client, "landlord")
    other, _ = _register(client, "student")
    key = f"id_document/{owner_id}/{uuid.uuid4()}.pdf"
    body = b"secret-doc-bytes"
    resp = client.put(
        f"/api/v1/uploads/local/{key}",
        content=body,
        headers={**_headers(owner), "Content-Type": "application/pdf"},
    )
    assert resp.status_code == 200, resp.text

    resp = client.get("/api/v1/uploads/url", params={"key": key})
    assert resp.status_code == 401

    resp = client.get("/api/v1/uploads/url", params={"key": key}, headers=_headers(other))
    assert resp.status_code == 403

    resp = client.get("/api/v1/uploads/url", params={"key": key}, headers=_headers(owner))
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["public"] is False
    assert payload["public_url"] is None
    assert payload["expires_in_seconds"] == 300
    assert payload["provider"] == "local"
    parsed = urlparse(payload["url"])
    resp = client.get(parsed.path + "?" + parsed.query)
    assert resp.status_code == 200
    assert resp.content == body

    expired = download_signature(key, 1)
    resp = client.get(f"/api/v1/files/{key}?expires=1&signature={expired}")
    assert resp.status_code == 403
    resp = client.get(f"/api/v1/files/{key}?expires=9999999999&signature=abcd")
    assert resp.status_code == 403


def test_admin_can_read_private_url(client):
    import os
    import sqlite3

    _owner, owner_id = _register(client, "landlord")
    admin_token, admin_id = _register(client, "seeker")
    url = os.environ["DATABASE_URL"]
    path = url.split("///", 1)[1]
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute("UPDATE users SET role='admin' WHERE id=?", (admin_id,))
        conn.commit()
    finally:
        conn.close()

    key = f"chat_attachment/{owner_id}/{uuid.uuid4()}.pdf"
    resp = client.get("/api/v1/uploads/url", params={"key": key}, headers=_headers(admin_token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["public"] is False


def test_public_url_endpoint_needs_no_ownership(client):
    owner, owner_id = _register(client, "landlord")
    other, _ = _register(client, "student")
    key = f"roommate_photo/{owner_id}/{uuid.uuid4()}.webp"
    resp = client.get("/api/v1/uploads/url", params={"key": key}, headers=_headers(other))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["public"] is True
    assert body["url"] == f"{get_settings().backend_url}/api/v1/files/{key}"
    assert body["expires_in_seconds"] is None


@pytest.mark.parametrize(
    ("content_type", "extension", "media_type", "body"),
    [
        ("video/mp4", ".mp4", "video/mp4", b"\x00\x00\x00\x18ftypmp42"),
        ("video/webm", ".webm", "video/webm", b"\x1a\x45\xdf\xa3webm"),
        ("video/quicktime", ".mov", "video/quicktime", b"\x00\x00\x00\x14ftypqt  "),
    ],
)
def test_property_video_presign_put_complete_and_public_read(
    client, content_type, extension, media_type, body
):
    owner, user_id = _register(client, "landlord")
    stranger, _ = _register(client, "student")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "property_video", "content_type": content_type, "max_bytes": 100 * _MB},
        headers=_headers(owner),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    key = data["key"]
    assert data["object_key"] == key
    assert data["provider"] == "local"
    assert data["method"] == "PUT"
    assert data["public"] is True
    assert data["purpose"] == "property_video"
    assert data["max_bytes"] == 100 * _MB
    assert key.startswith(f"property_video/{user_id}/")
    assert key.endswith(extension)
    assert data["required_headers"]["Content-Type"] == content_type
    assert data["headers"]["X-Max-Bytes"] == str(100 * _MB)
    public_url = f"{get_settings().backend_url}/api/v1/files/{key}"
    assert data["public_url"] == public_url

    path = urlparse(data["upload_url"]).path
    resp = client.put(
        path,
        content=body,
        headers={**_headers(owner), **data["required_headers"]},
    )
    assert resp.status_code == 200, resp.text

    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "property_video"},
        headers=_headers(owner),
    )
    assert resp.status_code == 200, resp.text
    done = resp.json()
    assert done["provider"] == "local"
    assert done["key"] == key
    assert done["object_key"] == key
    assert done["purpose"] == "property_video"
    assert done["public"] is True
    assert done["content_type"] == content_type
    assert done["size_bytes"] == len(body)
    assert done["url"] == public_url
    assert done["public_url"] == public_url
    assert done["expires_in_seconds"] is None

    resp = client.get("/api/v1/uploads/url", params={"key": key}, headers=_headers(stranger))
    assert resp.status_code == 200, resp.text
    assert resp.json()["public"] is True
    assert resp.json()["public_url"] == public_url
    assert resp.json()["url"] == public_url

    resp = client.get(f"/api/v1/files/{key}")
    assert resp.status_code == 200
    assert resp.headers["content-type"].split(";", 1)[0] == media_type
    assert resp.headers["accept-ranges"] == "bytes"
    assert resp.content == body

    resp = client.get(f"/api/v1/files/{key}", headers={"Range": "bytes=0-3"})
    assert resp.status_code == 206
    assert resp.headers["content-type"].split(";", 1)[0] == media_type
    assert resp.headers["content-range"] == f"bytes 0-3/{len(body)}"
    assert resp.content == body[:4]


def test_property_video_accepts_codec_parameter(client):
    token, _ = _register(client, "landlord")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={
            "purpose": "property_video",
            "content_type": 'video/mp4; codecs="avc1.42E01E, mp4a.40.2"',
            "max_bytes": 8 * _MB,
        },
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["headers"]["Content-Type"] == "video/mp4"
    assert data["key"].endswith(".mp4")
    assert data["public"] is True
    assert data["max_bytes"] == 100 * _MB


@pytest.mark.parametrize(
    "content_type",
    ["image/jpeg", "image/png", "image/webp", "video/ogg", "application/octet-stream", "text/plain"],
)
def test_property_video_rejects_non_video_content_types(client, content_type):
    token, _ = _register(client, "landlord")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "property_video", "content_type": content_type, "max_bytes": 100 * _MB},
        headers=_headers(token),
    )
    assert resp.status_code == 422
    details = resp.json()["error"]["details"]
    assert details["content_type"] == content_type
    assert details["allowed_content_types"] == ["video/mp4", "video/quicktime", "video/webm"]


def test_property_video_rejects_oversized_max_bytes(client):
    from app.integrations.storage.local import save_local_upload

    token, user_id = _register(client, "landlord")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={
            "purpose": "property_video",
            "content_type": "video/mp4",
            "max_bytes": 100 * _MB + 1,
        },
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["max_bytes"] == 100 * _MB
    assert data["headers"]["X-Max-Bytes"] == str(100 * _MB)
    assert data["public_url"]

    key = data["key"]
    resp = client.put(
        urlparse(data["upload_url"]).path,
        content=b"x" * 64,
        headers={
            **_headers(token),
            "Content-Type": "video/mp4",
            "X-Max-Bytes": str(100 * _MB + 1),
        },
    )
    assert resp.status_code == 200, resp.text

    over = f"property_video/{user_id}/{uuid.uuid4()}.webm"
    save_local_upload(over, b"x", "video/webm")
    with object_path(over).open("r+b") as handle:
        handle.seek(100 * _MB)
        handle.write(b"x")

    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": over, "purpose": "property_video"},
        headers=_headers(token),
    )
    assert resp.status_code == 422, resp.text
    details = resp.json()["error"]["details"]
    assert details["max_bytes"] == 100 * _MB
    assert details["size_bytes"] == 100 * _MB + 1

    resp = client.put(
        f"/api/v1/uploads/local/{key}",
        content=b"x" * (100 * _MB + 1),
        headers={
            **_headers(token),
            "Content-Type": "video/mp4",
            "X-Max-Bytes": str(200 * _MB),
        },
    )
    assert resp.status_code == 422


def test_object_key_traversal_rejected(client):
    token, user_id = _register(client, "landlord")
    resp = client.put(
        f"/api/v1/uploads/local/avatar/{user_id}/../secrets",
        content=b"nope",
        headers=_headers(token),
    )
    assert resp.status_code == 422
