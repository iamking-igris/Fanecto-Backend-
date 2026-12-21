"""Persist private inspection media keys, never browser URLs or signed links."""
import asyncio

from app.core.exceptions import FanectoError, ForbiddenError, ValidationAppError
from app.integrations.storage.base import StorageError
from app.integrations.storage.factory import get_storage_provider
from app.integrations.storage.purposes import (
    DOWNLOAD_URL_EXPIRES_SECONDS, InvalidObjectKey, normalize_content_type, parse_object_key,
)

MAX_PHOTOS = 20


def _key(value, purpose, owner_id):
    if not isinstance(value, str):
        raise ValidationAppError("Invalid inspection media key")
    try:
        parsed = parse_object_key(value)
    except InvalidObjectKey:
        raise ValidationAppError("Invalid inspection media key") from None
    if parsed.owner_id != owner_id:
        raise ForbiddenError("Inspection media must belong to the assigned inspector")
    if parsed.purpose != purpose:
        raise ValidationAppError("Incorrect inspection media type")
    return parsed


async def validate_report_media(body: dict, owner_id: str) -> dict:
    """Check all uploaded objects before the report becomes final/payout eligible."""
    result = dict(body)
    photos = result.get("evidenceKeys", [])
    video = result.get("videoKey")
    if not isinstance(photos, list) or len(photos) > MAX_PHOTOS:
        raise ValidationAppError("Attach at most 20 inspection photos")
    if any(result.get(field) for field in ("evidence", "photos", "videoUrl")):
        raise ValidationAppError("Upload inspection media before submitting the report")
    parsed = [_key(value, "inspection_photo", owner_id) for value in photos]
    if len({item.key for item in parsed}) != len(parsed):
        raise ValidationAppError("Duplicate inspection photos")
    if video is not None:
        parsed.append(_key(video, "inspection_video", owner_id))
    if parsed:
        storage = get_storage_provider()

        async def check(item):
            try:
                stat = await storage.stat_object(object_key=item.key, public=False)
            except StorageError:
                raise FanectoError("Could not confirm inspection media storage. Retry submission.",
                                   code="storage_error", status_code=502) from None
            if stat is None or not 0 < stat.size <= item.policy.max_bytes:
                raise ValidationAppError("Inspection media is missing, empty or too large. Upload it again.")
            if normalize_content_type(stat.content_type) not in item.policy.content_types:
                raise ValidationAppError("Inspection media has an unsupported file type")

        await asyncio.gather(*(check(item) for item in parsed))
    result.pop("mediaUnavailable", None)
    return result


async def render_report_media(body: dict, owner_id: str) -> dict:
    """Called only after report viewer authorization. Links are not persisted."""
    result = dict(body)
    result.pop("mediaUnavailable", None)
    legacy_count = 0
    # Old reports used blob: URLs which only work in the original browser.
    # Do not expose arbitrary externally supplied URLs or expired signed URLs.
    old_photos = result.get("evidence")
    legacy_count += len(old_photos) if isinstance(old_photos, list) else 0
    legacy_count += int(bool(result.get("videoUrl")))
    if not old_photos and isinstance(result.get("photos"), list):
        legacy_count += len(result["photos"])
    if result.get("photos"):
        result.pop("photos", None)
    if old_photos:
        result["evidence"] = []
    if result.get("videoUrl"):
        result.pop("videoUrl", None)

    keys = result.get("evidenceKeys", [])
    video_key = result.get("videoKey")
    if not isinstance(keys, list):
        keys = []
    has_media = bool(keys or video_key)
    if has_media:
        # No HEAD request on every read: existence/type were confirmed at submit.
        storage = get_storage_provider()

        async def link(value, purpose):
            try:
                item = _key(value, purpose, owner_id)
                return await storage.create_download_url(
                    object_key=item.key, public=False, expires_in_seconds=DOWNLOAD_URL_EXPIRES_SECONDS,
                )
            except (ValidationAppError, ForbiddenError, StorageError):
                return None

        links = await asyncio.gather(*(link(k, "inspection_photo") for k in keys[:MAX_PHOTOS]))
        result["evidence"] = [url for url in links if url]
        unavailable = len(links) - len(result["evidence"])
        if video_key:
            url = await link(video_key, "inspection_video")
            if url:
                result["videoUrl"] = url
            else:
                unavailable += 1
        if unavailable:
            result["mediaUnavailable"] = {"legacy": legacy_count, "temporary": unavailable}
    if legacy_count and "mediaUnavailable" not in result:
        result["mediaUnavailable"] = {"legacy": legacy_count, "temporary": 0}
    return result
