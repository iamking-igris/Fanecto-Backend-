"""Compressed WebP display variants for public listing photos and avatars.

Variants sit next to the original in the public bucket:

    property_image/{user}/{uuid}.jpg
    property_image/{user}/{uuid}.thumb.webp
    property_image/{user}/{uuid}.medium.webp

A failed variant never raises to the caller. Upload and attach stay successful
and the missing URL stays null.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass

from fastapi.concurrency import run_in_threadpool
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.storage.base import StorageError
from app.integrations.storage.factory import get_storage_provider, stored_object_url
from app.integrations.storage.purposes import InvalidObjectKey, parse_object_key
from app.models.property import PropertyImage
from app.models.user import User

logger = logging.getLogger(__name__)

DISPLAY_IMAGE_PURPOSES = frozenset({"property_image", "avatar", "roommate_photo"})
THUMB_MAX_WIDTH = 480
MEDIUM_MAX_WIDTH = 1280
THUMB_QUALITY = 72
MEDIUM_QUALITY = 80
# Listing photos are capped at 10 MiB. Read a little past that so a truncated
# object cannot be mistaken for a complete original.
MAX_ORIGINAL_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000

_VARIANT_SUFFIX = {
    "thumb": ".thumb.webp",
    "medium": ".medium.webp",
}


@dataclass(frozen=True)
class VariantKeys:
    thumb_object_key: str | None
    medium_object_key: str | None


def variant_object_key(original_key: str, variant: str) -> str:
    suffix = _VARIANT_SUFFIX[variant]
    if "." in original_key.rsplit("/", 1)[-1]:
        stem = original_key.rsplit(".", 1)[0]
    else:
        stem = original_key
    return f"{stem}{suffix}"


def variant_url(object_key: str | None) -> str | None:
    if not object_key:
        return None
    return stored_object_url(object_key)


def image_variant_urls(
    *,
    thumb_object_key: str | None,
    medium_object_key: str | None,
) -> dict[str, str | None]:
    return {
        "thumb_url": variant_url(thumb_object_key),
        "medium_url": variant_url(medium_object_key),
    }


def property_image_payload(image: PropertyImage) -> dict:
    payload = {
        "id": image.id,
        "url": stored_object_url(image.object_key),
        "is_cover": image.is_cover,
        "sort_order": image.sort_order,
    }
    payload.update(
        image_variant_urls(
            thumb_object_key=image.thumb_object_key,
            medium_object_key=image.medium_object_key,
        )
    )
    return payload


def is_display_image_key(object_key: str) -> bool:
    try:
        parsed = parse_object_key(object_key)
    except InvalidObjectKey:
        return False
    return parsed.purpose in DISPLAY_IMAGE_PURPOSES and parsed.policy.public


def _prepare_image(data: bytes) -> Image.Image:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with Image.open(io.BytesIO(data)) as source:
        source.load()
        image = ImageOps.exif_transpose(source)
        if image is None:
            image = source.copy()
        else:
            image = image.copy()
    if getattr(image, "n_frames", 1) > 1:
        image.seek(0)
        image = image.copy()
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        return image.convert("RGBA")
    if image.mode != "RGB":
        return image.convert("RGB")
    return image


def _resize_to_width(image: Image.Image, max_width: int) -> Image.Image:
    width, height = image.size
    if width <= max_width:
        return image
    new_height = max(1, round(height * (max_width / width)))
    return image.resize((max_width, new_height), Image.Resampling.LANCZOS)


def encode_webp_variant(data: bytes, *, max_width: int, quality: int) -> bytes:
    image = _prepare_image(data)
    resized = _resize_to_width(image, max_width)
    buffer = io.BytesIO()
    resized.save(buffer, format="WEBP", quality=quality, method=6)
    return buffer.getvalue()


def build_variants(data: bytes) -> dict[str, bytes]:
    return {
        "thumb": encode_webp_variant(data, max_width=THUMB_MAX_WIDTH, quality=THUMB_QUALITY),
        "medium": encode_webp_variant(data, max_width=MEDIUM_MAX_WIDTH, quality=MEDIUM_QUALITY),
    }


async def _store_variant(object_key: str, body: bytes) -> None:
    storage = get_storage_provider()
    await storage.put_object_bytes(
        object_key=object_key,
        body=body,
        content_type="image/webp",
        public=True,
    )


async def generate_variants_for_key(object_key: str) -> VariantKeys:
    """Create missing WebP variants for a public display image.

    Returns the keys that exist after this call. Either key may be null when
    that variant could not be written.
    """
    empty = VariantKeys(None, None)
    if not is_display_image_key(object_key):
        return empty
    try:
        parsed = parse_object_key(object_key)
    except InvalidObjectKey:
        return empty

    storage = get_storage_provider()
    thumb_key = variant_object_key(object_key, "thumb")
    medium_key = variant_object_key(object_key, "medium")
    try:
        thumb_stat = await storage.stat_object(object_key=thumb_key, public=True)
        medium_stat = await storage.stat_object(object_key=medium_key, public=True)
    except Exception:
        logger.warning(
            "Image variant stat failed: purpose=%s exception_type=stat",
            parsed.purpose,
        )
        thumb_stat = None
        medium_stat = None

    have_thumb = thumb_stat is not None and thumb_stat.size > 0
    have_medium = medium_stat is not None and medium_stat.size > 0
    if have_thumb and have_medium:
        return VariantKeys(thumb_key, medium_key)

    try:
        original = await storage.get_object_bytes(
            object_key=object_key,
            public=parsed.policy.public,
            max_bytes=MAX_ORIGINAL_BYTES,
        )
    except (StorageError, Exception) as exc:
        logger.warning(
            "Image variant original read failed: purpose=%s exception_type=%s",
            parsed.purpose,
            type(exc).__name__,
        )
        return VariantKeys(thumb_key if have_thumb else None, medium_key if have_medium else None)

    if not original:
        logger.warning("Image variant original missing: purpose=%s", parsed.purpose)
        return VariantKeys(thumb_key if have_thumb else None, medium_key if have_medium else None)

    try:
        encoded = await run_in_threadpool(build_variants, original)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        logger.warning(
            "Image variant encode failed: purpose=%s exception_type=%s",
            parsed.purpose,
            type(exc).__name__,
        )
        return VariantKeys(thumb_key if have_thumb else None, medium_key if have_medium else None)
    except Exception as exc:
        logger.warning(
            "Image variant encode failed: purpose=%s exception_type=%s",
            parsed.purpose,
            type(exc).__name__,
        )
        return VariantKeys(thumb_key if have_thumb else None, medium_key if have_medium else None)

    if not have_thumb:
        try:
            await _store_variant(thumb_key, encoded["thumb"])
            have_thumb = True
        except Exception as exc:
            logger.warning(
                "Image thumb store failed: purpose=%s exception_type=%s",
                parsed.purpose,
                type(exc).__name__,
            )
    if not have_medium:
        try:
            await _store_variant(medium_key, encoded["medium"])
            have_medium = True
        except Exception as exc:
            logger.warning(
                "Image medium store failed: purpose=%s exception_type=%s",
                parsed.purpose,
                type(exc).__name__,
            )
    return VariantKeys(thumb_key if have_thumb else None, medium_key if have_medium else None)


async def ensure_variants_for_key(object_key: str) -> VariantKeys:
    try:
        return await generate_variants_for_key(object_key)
    except Exception as exc:
        logger.warning(
            "Image variant generation failed: exception_type=%s",
            type(exc).__name__,
        )
        return VariantKeys(None, None)


async def apply_variants_to_property_image(image: PropertyImage) -> PropertyImage:
    keys = await ensure_variants_for_key(image.object_key)
    if keys.thumb_object_key:
        image.thumb_object_key = keys.thumb_object_key
    if keys.medium_object_key:
        image.medium_object_key = keys.medium_object_key
    return image


async def apply_variants_to_avatar(user: User) -> User:
    if not user.avatar_object_key:
        user.avatar_thumb_object_key = None
        user.avatar_medium_object_key = None
        return user
    keys = await ensure_variants_for_key(user.avatar_object_key)
    user.avatar_thumb_object_key = keys.thumb_object_key
    user.avatar_medium_object_key = keys.medium_object_key
    return user


async def remember_avatar_variants(db: AsyncSession, user_id: str, object_key: str, keys: VariantKeys) -> None:
    user = await db.get(User, user_id)
    if user is None or user.avatar_object_key != object_key:
        return
    user.avatar_thumb_object_key = keys.thumb_object_key
    user.avatar_medium_object_key = keys.medium_object_key


async def delete_variants_for_key(object_key: str) -> None:
    storage = get_storage_provider()
    for variant in ("thumb", "medium"):
        key = variant_object_key(object_key, variant)
        try:
            await storage.delete_object(object_key=key, public=True)
        except Exception as exc:
            logger.warning(
                "Image variant delete failed: exception_type=%s",
                type(exc).__name__,
            )
