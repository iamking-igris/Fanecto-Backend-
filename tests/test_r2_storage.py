"""R2 provider tests. The S3 client is a mock; nothing talks to Cloudflare."""

import uuid
from urllib.parse import urlparse

import boto3
import pytest
from botocore.exceptions import ClientError

from app.core.config import get_settings
from app.integrations.storage.factory import clear_storage_provider_cache

_MB = 1024 * 1024

# Obvious stand-ins. These are not account credentials.
_R2_ENV = {
    "R2_ACCOUNT_ID": "testaccountid",
    "R2_ACCESS_KEY_ID": "test-access-key",
    "R2_SECRET_ACCESS_KEY": "test-secret-key",
    "R2_BUCKET_NAME": "fanecto-private",
    "R2_PUBLIC_BUCKET_NAME": "fanecto-public",
    "R2_PUBLIC_BASE_URL": "https://cdn.example.test",
}


class _S3:
    def __init__(self):
        self.client = None
        self.calls: list[dict] = []


@pytest.fixture
def r2_env(monkeypatch):
    for key, value in _R2_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("R2_ENDPOINT_URL", raising=False)
    get_settings.cache_clear()
    clear_storage_provider_cache()
    yield
    clear_storage_provider_cache()
    get_settings.cache_clear()


@pytest.fixture
def s3(monkeypatch):
    from unittest.mock import MagicMock

    handle = _S3()
    mock = MagicMock()
    mock.generate_presigned_url.return_value = "https://signed.example.test/put"
    mock.head_object.return_value = {"ContentLength": 24, "ContentType": "image/jpeg"}

    def factory(*args, **kwargs):
        handle.calls.append({"args": args, "kwargs": kwargs})
        return mock

    handle.client = mock
    monkeypatch.setattr(boto3, "client", factory)
    return handle


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _register(client, role: str = "landlord") -> tuple[str, str]:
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


def _presign(client, token: str, purpose: str, content_type: str) -> dict:
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": purpose, "content_type": content_type, "filename": "my photo.jpg"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_verification_upload_uses_authenticated_private_bucket_without_presign(client, r2_env, s3):
    token, user_id = _register(client)
    pdf = b"%PDF-1.4\nSynthetic evidence\n%%EOF"
    response = client.post("/api/v1/trust/evidence?acknowledged=true&adult_confirmed=true",
                           headers={**_headers(token), "Content-Type": "application/pdf"}, content=pdf)
    assert response.status_code == 200, response.text
    key = response.json()["object_key"]
    assert key.startswith(f"id_document/{user_id}/")
    assert s3.client.generate_presigned_url.call_count == 0
    assert s3.client.put_object.call_args.kwargs == {
        "Bucket": "fanecto-private", "Key": key, "Body": pdf,
        "ContentType": "application/pdf", "CacheControl": "private, no-store",
        "ContentDisposition": "attachment",
    }


def test_r2_client_uses_account_endpoint_and_sigv4(client, r2_env, s3):
    token, user_id = _register(client)
    data = _presign(client, token, "property_image", "image/jpeg")
    assert s3.calls, "boto3 client was not constructed"
    kwargs = s3.calls[0]["kwargs"]
    assert kwargs["endpoint_url"] == "https://testaccountid.r2.cloudflarestorage.com"
    assert kwargs["region_name"] == "auto"
    assert kwargs["aws_access_key_id"] == "test-access-key"
    assert kwargs["aws_secret_access_key"] == "test-secret-key"
    config = kwargs["config"]
    assert config.signature_version == "s3v4"
    assert config.request_checksum_calculation == "when_required"
    assert config.response_checksum_validation == "when_required"

    assert data["provider"] == "r2"
    assert data["method"] == "PUT"
    assert data["expires_in_seconds"] == 900
    assert data["required_headers"] == {"Content-Type": "image/jpeg"}
    assert "X-Max-Bytes" not in data["headers"]
    assert data["upload_url"] == "https://signed.example.test/put"
    assert data["public_url"] == f"https://cdn.example.test/{data['key']}"
    assert data["key"].startswith(f"property_image/{user_id}/")
    assert "photo" not in data["key"]

    put = s3.client.generate_presigned_url.call_args
    assert put.args[0] == "put_object"
    assert put.kwargs["Params"]["Bucket"] == "fanecto-public"
    assert put.kwargs["Params"]["Key"] == data["key"]
    assert put.kwargs["Params"]["ContentType"] == "image/jpeg"
    assert put.kwargs["ExpiresIn"] == 900
    assert put.kwargs["HttpMethod"] == "PUT"


def test_private_presign_uses_private_bucket(client, r2_env, s3):
    token, _ = _register(client, "landlord")
    data = _presign(client, token, "id_document", "application/pdf")
    assert data["public_url"] is None
    assert data["public"] is False
    put = s3.client.generate_presigned_url.call_args
    assert put.kwargs["Params"]["Bucket"] == "fanecto-private"
    assert put.kwargs["Params"]["ContentType"] == "application/pdf"


def test_explicit_endpoint_overrides_account_host(client, r2_env, s3, monkeypatch):
    monkeypatch.setenv("R2_ENDPOINT_URL", "https://storage.example.test")
    get_settings.cache_clear()
    clear_storage_provider_cache()
    token, _ = _register(client)
    _presign(client, token, "avatar", "image/png")
    assert s3.calls[0]["kwargs"]["endpoint_url"] == "https://storage.example.test"


def test_incomplete_r2_settings_fall_back_to_local(client, s3, monkeypatch):
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "test-access-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "test-secret-key")
    monkeypatch.delenv("R2_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("R2_ENDPOINT_URL", raising=False)
    get_settings.cache_clear()
    clear_storage_provider_cache()
    token, _ = _register(client)
    data = _presign(client, token, "avatar", "image/jpeg")
    assert data["provider"] == "local"
    assert s3.calls == []
    assert urlparse(data["upload_url"]).path.startswith("/api/v1/uploads/local/")


@pytest.mark.parametrize(
    ("content_type", "extension"),
    [
        ("video/mp4", ".mp4"),
        ("video/webm", ".webm"),
        ("video/quicktime", ".mov"),
    ],
)
def test_property_video_uses_public_bucket(client, r2_env, s3, content_type, extension):
    token, user_id = _register(client)
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "property_video", "content_type": content_type, "max_bytes": 100 * _MB},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["provider"] == "r2"
    assert data["public"] is True
    assert data["max_bytes"] == 100 * _MB
    assert data["key"].startswith(f"property_video/{user_id}/")
    assert data["key"].endswith(extension)
    assert data["public_url"] == f"https://cdn.example.test/{data['key']}"
    assert data["required_headers"] == {"Content-Type": content_type}

    put = s3.client.generate_presigned_url.call_args
    assert put.args[0] == "put_object"
    assert put.kwargs["Params"]["Bucket"] == "fanecto-public"
    assert put.kwargs["Params"]["Key"] == data["key"]
    assert put.kwargs["Params"]["ContentType"] == content_type

    s3.client.head_object.return_value = {"ContentLength": 4096, "ContentType": content_type}
    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": data["key"], "purpose": "property_video"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["public"] is True
    assert body["public_url"] == f"https://cdn.example.test/{data['key']}"
    assert body["url"] == body["public_url"]
    assert body["content_type"] == content_type
    head = s3.client.head_object.call_args
    assert head.kwargs["Bucket"] == "fanecto-public"
    assert head.kwargs["Key"] == data["key"]

    resp = client.get(f"/api/v1/files/{data['key']}", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == body["public_url"]


def test_property_video_r2_complete_rejects_oversize_and_non_video(client, r2_env, s3):
    token, user_id = _register(client)
    key = f"property_video/{user_id}/{uuid.uuid4()}.mp4"
    s3.client.head_object.return_value = {
        "ContentLength": 100 * _MB + 1,
        "ContentType": "video/mp4",
    }
    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "property_video"},
        headers=_headers(token),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["details"]["max_bytes"] == 100 * _MB

    s3.client.head_object.return_value = {"ContentLength": 20, "ContentType": "image/jpeg"}
    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "property_video"},
        headers=_headers(token),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["details"]["content_type"] == "image/jpeg"


def test_public_presign_requires_base_url(client, r2_env, s3, monkeypatch):
    monkeypatch.setenv("R2_PUBLIC_BASE_URL", "")
    get_settings.cache_clear()
    clear_storage_provider_cache()
    token, _ = _register(client)
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "avatar", "content_type": "image/jpeg"},
        headers=_headers(token),
    )
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "storage_not_configured"

    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "id_document", "content_type": "application/pdf"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["provider"] == "r2"


def test_complete_checks_head_and_returns_public_url(client, r2_env, s3):
    token, _ = _register(client)
    data = _presign(client, token, "property_image", "image/jpeg")
    s3.client.head_object.return_value = {"ContentLength": 4096, "ContentType": "image/jpeg"}
    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": data["key"], "purpose": "property_image"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["provider"] == "r2"
    assert body["size_bytes"] == 4096
    assert body["content_type"] == "image/jpeg"
    assert body["public_url"] == f"https://cdn.example.test/{data['key']}"
    headed_keys = [call.kwargs["Key"] for call in s3.client.head_object.call_args_list]
    assert data["key"] in headed_keys
    original_head = next(
        call for call in s3.client.head_object.call_args_list if call.kwargs["Key"] == data["key"]
    )
    assert original_head.kwargs["Bucket"] == "fanecto-public"


def test_complete_normalizes_content_type_and_rejects_limits(client, r2_env, s3):
    token, user_id = _register(client)
    key = f"avatar/{user_id}/{uuid.uuid4()}.jpg"
    s3.client.head_object.return_value = {
        "ContentLength": 100,
        "ContentType": "image/jpeg; charset=binary",
    }
    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "avatar"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["content_type"] == "image/jpeg"

    s3.client.head_object.return_value = {"ContentLength": 10 * _MB + 1, "ContentType": "image/jpeg"}
    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "avatar"},
        headers=_headers(token),
    )
    assert resp.status_code == 422

    s3.client.head_object.return_value = {"ContentLength": 20, "ContentType": "text/html"}
    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "avatar"},
        headers=_headers(token),
    )
    assert resp.status_code == 422

    s3.client.head_object.side_effect = ClientError(
        {
            "Error": {"Code": "NoSuchKey", "Message": "missing"},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        },
        "HeadObject",
    )
    resp = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "avatar"},
        headers=_headers(token),
    )
    assert resp.status_code == 404


def test_private_url_is_presigned_get(client, r2_env, s3):
    owner, owner_id = _register(client, "student")
    other, _ = _register(client, "student")
    key = f"inspection_video/{owner_id}/{uuid.uuid4()}.mp4"

    def _sign(operation, **kwargs):
        return f"https://signed.example.test/{operation}/{kwargs['Params']['Bucket']}"

    s3.client.generate_presigned_url.side_effect = _sign

    resp = client.get("/api/v1/uploads/url", params={"key": key}, headers=_headers(other))
    assert resp.status_code == 403

    resp = client.get("/api/v1/uploads/url", params={"key": key}, headers=_headers(owner))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["url"] == "https://signed.example.test/get_object/fanecto-private"
    assert body["public_url"] is None
    assert body["expires_in_seconds"] == 300
    signed = s3.client.generate_presigned_url.call_args
    assert signed.args[0] == "get_object"
    assert signed.kwargs["Params"]["Bucket"] == "fanecto-private"
    assert signed.kwargs["ExpiresIn"] == 300


def test_public_url_endpoint_does_not_presign_get(client, r2_env, s3):
    token, user_id = _register(client)
    key = f"avatar/{user_id}/{uuid.uuid4()}.jpg"
    resp = client.get("/api/v1/uploads/url", params={"key": key}, headers=_headers(token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["url"] == f"https://cdn.example.test/{key}"
    assert s3.client.generate_presigned_url.call_count == 0


def test_files_route_redirects_to_r2_when_bytes_are_not_local(client, r2_env, s3):
    token, user_id = _register(client)
    key = f"avatar/{user_id}/{uuid.uuid4()}.jpg"
    resp = client.get(f"/api/v1/files/{key}", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == f"https://cdn.example.test/{key}"

    private = f"id_document/{user_id}/{uuid.uuid4()}.pdf"
    s3.client.generate_presigned_url.return_value = "https://signed.example.test/get"
    resp = client.get(
        f"/api/v1/files/{private}",
        headers=_headers(token),
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://signed.example.test/get"


def test_avatar_url_uses_public_base_for_avatar_keys(client, r2_env, s3):
    token, user_id = _register(client)
    key = f"avatar/{user_id}/{uuid.uuid4()}.jpg"
    resp = client.patch(
        "/api/v1/auth/me",
        json={"avatar_object_key": key},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["avatar_url"] == f"https://cdn.example.test/{key}"

    resp = client.patch(
        "/api/v1/auth/me",
        json={"avatar_object_key": "avatars/pic1.jpg"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["avatar_url"] == f"{get_settings().backend_url}/api/v1/files/avatars/pic1.jpg"
