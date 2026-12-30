"""WebP listing-image variants: generation, API fields, and backfill."""

from __future__ import annotations

import io
import uuid
from urllib.parse import urlparse

from PIL import Image
from PIL.ExifTags import Base as ExifBase
from PIL.TiffImagePlugin import IFDRational

from app.core.config import get_settings
from app.integrations.storage.local import object_path, save_local_upload
from app.services.image_variants import (
    MEDIUM_MAX_WIDTH,
    THUMB_MAX_WIDTH,
    build_variants,
    encode_webp_variant,
    variant_object_key,
)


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


def _jpeg_bytes(
    size: tuple[int, int] = (1600, 900),
    *,
    color: tuple[int, int, int] = (20, 80, 160),
    orientation: int | None = None,
    gps: bool = False,
) -> bytes:
    image = Image.new("RGB", size, color)
    exif = Image.Exif()
    if orientation is not None:
        exif[ExifBase.Orientation] = orientation
    if gps:
        gps_ifd = exif.get_ifd(ExifBase.GPSInfo)
        gps_ifd[1] = "N"
        gps_ifd[2] = (IFDRational(6), IFDRational(27), IFDRational(0))
        gps_ifd[3] = "E"
        gps_ifd[4] = (IFDRational(3), IFDRational(23), IFDRational(0))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=90, exif=exif)
    return buffer.getvalue()


def _upload_property_image(client, token: str, body: bytes) -> str:
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "property_image", "content_type": "image/jpeg"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    path = urlparse(data["upload_url"]).path
    put = client.put(
        path,
        content=body,
        headers={**_headers(token), **data["required_headers"]},
    )
    assert put.status_code == 200, put.text
    done = client.post(
        "/api/v1/uploads/complete",
        json={"key": data["key"], "purpose": "property_image"},
        headers=_headers(token),
    )
    assert done.status_code == 200, done.text
    return data["key"]


def _create_listing(client, token: str) -> dict:
    resp = client.post(
        "/api/v1/properties",
        json={
            "title": "Variant flat",
            "property_type": "flat",
            "state": "Lagos",
            "area": "Yaba",
            "rent_amount": 500000,
        },
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_encode_webp_variants_resize_and_strip_metadata():
    original = _jpeg_bytes((2000, 1000), orientation=6, gps=True)
    thumb = encode_webp_variant(original, max_width=THUMB_MAX_WIDTH, quality=72)
    medium = encode_webp_variant(original, max_width=MEDIUM_MAX_WIDTH, quality=80)

    with Image.open(io.BytesIO(original)) as source:
        assert source.getexif().get(ExifBase.Orientation) == 6
        assert source.getexif().get_ifd(ExifBase.GPSInfo)

    with Image.open(io.BytesIO(thumb)) as image:
        assert image.format == "WEBP"
        # Orientation 6 swaps the stored 2000x1000 pixels to 1000x2000.
        assert image.size == (480, 960)
        exif = image.getexif()
        assert not exif
        assert not exif.get_ifd(ExifBase.GPSInfo)

    with Image.open(io.BytesIO(medium)) as image:
        assert image.format == "WEBP"
        assert image.size == (1000, 2000)
        assert not image.getexif()
        assert not image.getexif().get_ifd(ExifBase.GPSInfo)

    small = encode_webp_variant(_jpeg_bytes((200, 100)), max_width=THUMB_MAX_WIDTH, quality=72)
    with Image.open(io.BytesIO(small)) as image:
        assert image.size == (200, 100)

    variants = build_variants(original)
    assert set(variants) == {"thumb", "medium"}
    assert variants["thumb"][:4] == b"RIFF"


def test_complete_upload_creates_variants_and_listing_api_exposes_urls(client):
    token, _user_id = _register(client, "landlord")
    body = _jpeg_bytes((1800, 1200))
    key = _upload_property_image(client, token, body)
    thumb_key = variant_object_key(key, "thumb")
    medium_key = variant_object_key(key, "medium")
    assert object_path(thumb_key).is_file()
    assert object_path(medium_key).is_file()

    thumb_read = client.get(f"/api/v1/files/{thumb_key}")
    medium_read = client.get(f"/api/v1/files/{medium_key}")
    assert thumb_read.status_code == 200
    assert medium_read.status_code == 200
    with Image.open(io.BytesIO(thumb_read.content)) as image:
        assert image.format == "WEBP"
        assert image.size[0] == THUMB_MAX_WIDTH
    with Image.open(io.BytesIO(medium_read.content)) as image:
        assert image.format == "WEBP"
        assert image.size[0] == MEDIUM_MAX_WIDTH

    listing = _create_listing(client, token)
    attached = client.post(
        f"/api/v1/properties/{listing['id']}/images",
        json={"object_key": key, "is_cover": True},
        headers=_headers(token),
    )
    assert attached.status_code == 200, attached.text
    image = attached.json()
    base = get_settings().backend_url
    assert image["url"] == f"{base}/api/v1/files/{key}"
    assert image["thumb_url"] == f"{base}/api/v1/files/{thumb_key}"
    assert image["medium_url"] == f"{base}/api/v1/files/{medium_key}"

    fetched = client.get(
        f"/api/v1/properties/{listing['id']}", headers=_headers(token)
    ).json()
    assert fetched["images"][0]["url"] == image["url"]
    assert fetched["images"][0]["thumb_url"] == image["thumb_url"]
    assert fetched["images"][0]["medium_url"] == image["medium_url"]

    published = client.post(
        f"/api/v1/properties/{listing['id']}/publish", headers=_headers(token)
    )
    assert published.status_code == 200, published.text
    listed = client.get("/api/v1/properties").json()
    match = next(item for item in listed if item["id"] == listing["id"])
    assert match["images"][0]["thumb_url"] == image["thumb_url"]
    assert match["images"][0]["medium_url"] == image["medium_url"]


def test_complete_includes_variant_urls(client):
    token, _ = _register(client, "landlord")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "property_image", "content_type": "image/jpeg"},
        headers=_headers(token),
    )
    data = resp.json()
    put = client.put(
        urlparse(data["upload_url"]).path,
        content=_jpeg_bytes((900, 600)),
        headers={**_headers(token), **data["required_headers"]},
    )
    assert put.status_code == 200, put.text
    done = client.post(
        "/api/v1/uploads/complete",
        json={"key": data["key"], "purpose": "property_image"},
        headers=_headers(token),
    )
    assert done.status_code == 200, done.text
    payload = done.json()
    assert payload["url"].endswith(data["key"])
    assert payload["thumb_url"].endswith(variant_object_key(data["key"], "thumb"))
    assert payload["medium_url"].endswith(variant_object_key(data["key"], "medium"))


def test_variant_failure_does_not_fail_upload_or_attach(client, monkeypatch):
    token, user_id = _register(client, "landlord")
    key = f"property_image/{user_id}/{uuid.uuid4()}.jpg"
    save_local_upload(key, b"not-an-image", "image/jpeg")

    done = client.post(
        "/api/v1/uploads/complete",
        json={"key": key, "purpose": "property_image"},
        headers=_headers(token),
    )
    assert done.status_code == 200, done.text
    assert done.json()["url"].endswith(key)
    assert done.json()["thumb_url"] is None
    assert done.json()["medium_url"] is None

    listing = _create_listing(client, token)
    attached = client.post(
        f"/api/v1/properties/{listing['id']}/images",
        json={"object_key": key},
        headers=_headers(token),
    )
    assert attached.status_code == 200, attached.text
    image = attached.json()
    assert image["url"].endswith(key)
    assert image["thumb_url"] is None
    assert image["medium_url"] is None

    async def _boom(_object_key: str):
        raise RuntimeError("encoder exploded")

    monkeypatch.setattr("app.services.image_variants.generate_variants_for_key", _boom)
    other = f"property_image/{user_id}/{uuid.uuid4()}.jpg"
    save_local_upload(other, _jpeg_bytes((640, 480)), "image/jpeg")
    attached = client.post(
        f"/api/v1/properties/{listing['id']}/images",
        json={"object_key": other},
        headers=_headers(token),
    )
    assert attached.status_code == 200, attached.text
    assert attached.json()["thumb_url"] is None
    assert attached.json()["medium_url"] is None


def test_avatar_complete_and_profile_expose_variant_urls(client):
    token, user_id = _register(client, "seeker")
    resp = client.post(
        "/api/v1/uploads/presign",
        json={"purpose": "avatar", "content_type": "image/jpeg"},
        headers=_headers(token),
    )
    data = resp.json()
    put = client.put(
        urlparse(data["upload_url"]).path,
        content=_jpeg_bytes((800, 800)),
        headers={**_headers(token), **data["required_headers"]},
    )
    assert put.status_code == 200, put.text
    done = client.post(
        "/api/v1/uploads/complete",
        json={"key": data["key"], "purpose": "avatar"},
        headers=_headers(token),
    )
    assert done.status_code == 200, done.text
    assert done.json()["thumb_url"]
    profile = client.patch(
        "/api/v1/auth/me",
        json={"avatar_object_key": data["key"]},
        headers=_headers(token),
    )
    assert profile.status_code == 200, profile.text
    body = profile.json()
    assert body["avatar_url"].endswith(data["key"])
    assert body["avatar_thumb_url"].endswith(variant_object_key(data["key"], "thumb"))
    assert body["avatar_medium_url"].endswith(variant_object_key(data["key"], "medium"))
    me = client.get("/api/v1/auth/me", headers=_headers(token)).json()
    assert me["avatar_thumb_url"] == body["avatar_thumb_url"]
    assert me["id"] == user_id


def test_existing_listing_image_without_variants_returns_null_urls(client):
    token, user_id = _register(client, "landlord")
    listing = _create_listing(client, token)
    key = f"property_image/{user_id}/{uuid.uuid4()}.jpg"
    save_local_upload(key, b"legacy-bytes", "image/jpeg")
    attached = client.post(
        f"/api/v1/properties/{listing['id']}/images",
        json={"object_key": key},
        headers=_headers(token),
    )
    assert attached.status_code == 200, attached.text
    image = attached.json()
    assert image["url"].endswith(key)
    assert image["thumb_url"] is None
    assert image["medium_url"] is None


def test_backfill_dry_run_limit_and_idempotent(client):
    token, user_id = _register(client, "landlord")
    listing = _create_listing(client, token)
    keys = []
    for _ in range(2):
        key = f"property_image/{user_id}/{uuid.uuid4()}.jpg"
        save_local_upload(key, _jpeg_bytes((1000, 700)), "image/jpeg")
        attached = client.post(
            f"/api/v1/properties/{listing['id']}/images",
            json={"object_key": key},
            headers=_headers(token),
        )
        assert attached.status_code == 200, attached.text
        keys.append(key)

    # Attach already generated variants. Remove them so backfill has work to do.
    for key in keys:
        for variant in ("thumb", "medium"):
            path = object_path(variant_object_key(key, variant))
            if path.is_file():
                path.unlink()
        import os
        import sqlite3

        db_path = os.environ["DATABASE_URL"].split("///", 1)[1]
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            conn.execute(
                "UPDATE property_images SET thumb_object_key=NULL, medium_object_key=NULL WHERE object_key=?",
                (key,),
            )
            conn.commit()
        finally:
            conn.close()

    from scripts.backfill_image_variants import run
    import asyncio

    dry = asyncio.run(run(dry_run=True, limit=None))
    assert dry == 0
    assert not object_path(variant_object_key(keys[0], "thumb")).is_file()

    missing_before = [
        key
        for key in keys
        if not object_path(variant_object_key(key, "thumb")).is_file()
    ]
    assert missing_before == keys
    limited = asyncio.run(run(dry_run=False, limit=1))
    assert limited == 0
    generated_here = [
        key
        for key in keys
        if object_path(variant_object_key(key, "thumb")).is_file()
    ]
    # --limit applies to the whole backlog, so this listing may still be waiting.
    assert len(generated_here) <= 1
    still_missing = [
        key
        for key in keys
        if not object_path(variant_object_key(key, "thumb")).is_file()
    ]
    assert still_missing

    full = asyncio.run(run(dry_run=False, limit=None))
    assert full == 0
    for key in keys:
        assert object_path(variant_object_key(key, "thumb")).is_file()
        assert object_path(variant_object_key(key, "medium")).is_file()

    again = asyncio.run(run(dry_run=False, limit=None))
    assert again == 0

    fetched = client.get(
        f"/api/v1/properties/{listing['id']}", headers=_headers(token)
    ).json()
    for image in fetched["images"]:
        assert image["thumb_url"]
        assert image["medium_url"]
