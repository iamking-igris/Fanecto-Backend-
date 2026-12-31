import mimetypes

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import get_settings
from app.core.exceptions import FanectoError, ForbiddenError, NotFoundError, ValidationAppError
from app.core.permissions import is_admin
from app.database.session import get_db
from app.integrations.storage.base import ObjectStat, StorageError
from app.integrations.storage.factory import (
    get_storage_provider,
    r2_configured,
    stored_object_url,
)
from app.integrations.storage.local import object_path, save_local_upload, signature_is_valid
from app.integrations.storage.purposes import (
    DOWNLOAD_URL_EXPIRES_SECONDS,
    POLICIES,
    InvalidObjectKey,
    ParsedObjectKey,
    UploadPolicy,
    make_object_key,
    normalize_content_type,
    parse_object_key,
    policy_for,
)
from app.models.user import User
from app.services.image_variants import (
    DISPLAY_IMAGE_PURPOSES,
    ensure_variants_for_key,
    image_variant_urls,
    remember_avatar_variants,
)

router = APIRouter(prefix="/uploads", tags=["uploads"])
files_router = APIRouter(prefix="/files", tags=["files"])

# A local PUT that omits X-Max-Bytes stays at 5 MB, which existing clients
# rely on. A provided header cannot raise that above the per-purpose cap.
DEFAULT_MAX_BYTES = 5_000_000

_PURPOSE_LIST = (
    "property_image|property_video|avatar|roommate_photo|id_document|"
    "inspection_photo|inspection_video|chat_attachment"
)

# Some platforms omit these from the mime database. Playback needs the real type.
_VIDEO_MEDIA_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".weba": "audio/webm",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
}


def _file_media_type(filename: str) -> str:
    dot = filename.rfind(".")
    suffix = filename[dot:].lower() if dot >= 0 else ""
    explicit = _VIDEO_MEDIA_TYPES.get(suffix)
    if explicit:
        return explicit
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def _check_key_safety(key: str) -> list[str]:
    """Reject path escapes; return the key's segments.

    This stays looser than parse_object_key so older public file URLs still
    resolve. Upload, complete, and signed-read paths use the strict parser.
    """
    if not key or key.startswith("/") or "\\" in key or "\x00" in key:
        raise ValidationAppError("Invalid object key")
    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValidationAppError("Invalid object key")
    return parts


def _require_policy(purpose: str) -> UploadPolicy:
    try:
        return policy_for(purpose)
    except KeyError:
        raise ValidationAppError("Unknown upload purpose") from None


def _parse_key(key: str) -> ParsedObjectKey:
    try:
        return parse_object_key(key)
    except InvalidObjectKey as exc:
        raise ValidationAppError(str(exc)) from None


def _require_document_upload_role(purpose: str, user: User) -> None:
    from app.services.trust import DOCUMENT_EXEMPT_ROLES
    if purpose == "id_document" and user.role in DOCUMENT_EXEMPT_ROLES:
        raise ForbiddenError("Identity document review is not required for this account.")


def _require_owner(parsed: ParsedObjectKey, user: User) -> None:
    if parsed.owner_id != user.id:
        raise ForbiddenError("Cannot upload to another user's object key")


def _require_reader(parsed: ParsedObjectKey, user: User) -> None:
    if parsed.policy.public or parsed.owner_id == user.id or is_admin(user.role):
        return
    raise ForbiddenError("Not allowed to access this file")


def _ensure_public_base(policy: UploadPolicy) -> None:
    if not policy.public:
        return
    settings = get_settings()
    if r2_configured(settings) and not settings.r2_public_base_url.strip():
        raise FanectoError(
            "R2_PUBLIC_BASE_URL is not configured",
            code="storage_not_configured",
            status_code=500,
        )


def _storage_failure(exc: StorageError) -> FanectoError:
    return FanectoError(exc.message, code="storage_error", status_code=502)


def _reject_stat(policy: UploadPolicy, stat: ObjectStat) -> None:
    content_type = normalize_content_type(stat.content_type)
    if content_type not in policy.content_types:
        raise ValidationAppError(
            "Content type is not allowed for this purpose",
            details={
                "content_type": content_type or None,
                "allowed_content_types": sorted(policy.content_types),
            },
        )
    if stat.size < 1:
        raise ValidationAppError("Uploaded object is empty")
    if stat.size > policy.max_bytes:
        raise ValidationAppError(
            "File is larger than the limit for this purpose",
            details={"size_bytes": stat.size, "max_bytes": policy.max_bytes},
        )


async def _read_stat(parsed: ParsedObjectKey) -> ObjectStat:
    storage = get_storage_provider()
    try:
        stat = await storage.stat_object(object_key=parsed.key, public=parsed.policy.public)
    except StorageError as exc:
        raise _storage_failure(exc) from None
    if stat is None:
        raise NotFoundError("Uploaded object not found")
    _reject_stat(parsed.policy, stat)
    return stat


async def _access_payload(parsed: ParsedObjectKey) -> dict:
    """URL block shared by complete and the read-url endpoint."""
    storage = get_storage_provider()
    if parsed.policy.public:
        _ensure_public_base(parsed.policy)
        url = stored_object_url(parsed.key)
        return {
            "provider": storage.name,
            "key": parsed.key,
            "object_key": parsed.key,
            "purpose": parsed.purpose,
            "public": True,
            "url": url,
            "public_url": url,
            "expires_in_seconds": None,
        }
    try:
        url = await storage.create_download_url(
            object_key=parsed.key,
            expires_in_seconds=DOWNLOAD_URL_EXPIRES_SECONDS,
            public=False,
        )
    except StorageError as exc:
        raise _storage_failure(exc) from None
    return {
        "provider": storage.name,
        "key": parsed.key,
        "object_key": parsed.key,
        "purpose": parsed.purpose,
        "public": False,
        "url": url,
        "public_url": None,
        "expires_in_seconds": DOWNLOAD_URL_EXPIRES_SECONDS,
    }


class UploadRequest(BaseModel):
    purpose: str = Field(description=_PURPOSE_LIST)
    content_type: str = "image/jpeg"
    # Accepted so existing clients keep working. The purpose limit wins.
    max_bytes: int | None = Field(default=None, ge=1)


class CompleteRequest(BaseModel):
    purpose: str = Field(description=_PURPOSE_LIST)
    key: str | None = None
    object_key: str | None = None


@router.post("/presign")
async def presign_upload(
    body: UploadRequest,
    user: User = Depends(get_current_user),
):
    """Mint a direct PUT target.

    The browser uploads to `upload_url` with `required_headers` (Content-Type
    is part of the R2 signature). Then call POST /uploads/complete.
    `key` and `object_key` are the same value. `headers` and `required_headers`
    are the same value.
    """
    policy = _require_policy(body.purpose)
    _require_document_upload_role(policy.purpose, user)
    if policy.purpose == "id_document" and get_settings().is_production and not r2_configured():
        raise FanectoError("Private verification storage is temporarily unavailable", status_code=503)
    content_type = normalize_content_type(body.content_type)
    if content_type not in policy.content_types:
        raise ValidationAppError(
            "Content type is not allowed for this purpose",
            details={
                "content_type": content_type or None,
                "allowed_content_types": sorted(policy.content_types),
            },
        )
    _ensure_public_base(policy)
    key = make_object_key(policy.purpose, user.id, content_type)
    storage = get_storage_provider()
    try:
        slot = await storage.create_upload_slot(
            object_key=key,
            content_type=content_type,
            max_bytes=policy.max_bytes,
            public=policy.public,
        )
    except StorageError as exc:
        raise _storage_failure(exc) from None
    return {
        "provider": storage.name,
        "key": slot.object_key,
        "object_key": slot.object_key,
        "upload_url": slot.upload_url,
        "method": slot.method,
        "headers": slot.headers,
        "required_headers": dict(slot.headers),
        "public_url": slot.public_url,
        "expires_in_seconds": slot.expires_in_seconds,
        "max_bytes": policy.max_bytes,
        "purpose": policy.purpose,
        "public": policy.public,
        "note": "PUT the file bytes to upload_url with required_headers, then POST /uploads/complete.",
    }


async def _attach_variant_urls(payload: dict, parsed: ParsedObjectKey, db: AsyncSession) -> dict:
    """Add optional variant URLs. Failures leave them null and never fail upload."""
    payload["thumb_url"] = None
    payload["medium_url"] = None
    if parsed.purpose not in DISPLAY_IMAGE_PURPOSES:
        return payload
    try:
        keys = await ensure_variants_for_key(parsed.key)
        payload.update(
            image_variant_urls(
                thumb_object_key=keys.thumb_object_key,
                medium_object_key=keys.medium_object_key,
            )
        )
        if parsed.purpose == "avatar":
            await remember_avatar_variants(db, parsed.owner_id, parsed.key, keys)
    except Exception:
        payload["thumb_url"] = None
        payload["medium_url"] = None
    return payload


@router.post("/complete")
async def complete_upload(
    body: CompleteRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Confirm a PUT landed and matches the purpose limits.

    Works for R2 (HEAD) and local storage (file stat). The key must belong to
    the caller. `purpose` must match the key prefix.
    """
    raw_key = (body.key or body.object_key or "").strip()
    if not raw_key:
        raise ValidationAppError("key is required")
    parsed = _parse_key(raw_key)
    if body.purpose != parsed.purpose:
        raise ValidationAppError("Purpose does not match object key")
    _require_owner(parsed, user)
    _require_document_upload_role(parsed.purpose, user)
    stat = await _read_stat(parsed)
    payload = await _access_payload(parsed)
    payload["content_type"] = normalize_content_type(stat.content_type)
    payload["size_bytes"] = stat.size
    return await _attach_variant_urls(payload, parsed, db)


@router.get("/url")
async def read_url(
    key: str = Query(min_length=1),
    user: User = Depends(get_current_user),
):
    """Resolve a key to a URL the browser can open.

    Public objects return the stable public URL. Private objects return a
    short-lived presigned GET (or a signed local files URL in development).
    Private reads are limited to the owner and admins.
    """
    parsed = _parse_key(key)
    _require_reader(parsed, user)
    return await _access_payload(parsed)


@router.api_route("/local/{key:path}", methods=["PUT", "POST"])
async def upload_local_file(
    key: str,
    request: Request,
    user: User = Depends(get_current_user),
    x_max_bytes: str | None = Header(default=None, alias="X-Max-Bytes"),
):
    """Receive raw upload bytes for a presigned local-storage slot."""
    parsed = _parse_key(key)
    if parsed.purpose == "id_document" and get_settings().is_production:
        raise ForbiddenError("Verification documents require private R2 storage")
    _require_owner(parsed, user)
    _require_document_upload_role(parsed.purpose, user)

    limit = DEFAULT_MAX_BYTES
    if x_max_bytes is not None:
        try:
            limit = int(x_max_bytes.strip())
        except ValueError as exc:
            raise ValidationAppError("Invalid X-Max-Bytes header") from exc
        if limit < 1:
            raise ValidationAppError("Invalid X-Max-Bytes header")
    limit = min(limit, parsed.policy.max_bytes)

    body = await request.body()
    if len(body) > limit:
        raise ValidationAppError("File too large")

    content_type = normalize_content_type(request.headers.get("content-type"))
    if parsed.purpose == "chat_attachment" and (r2_configured(get_settings()) or object_path(key).exists()):
        raise ForbiddenError("Use a new chat upload slot")
    save_local_upload(key, body, content_type or "application/octet-stream")

    settings = get_settings()
    payload = {
        "ok": True,
        "object_key": key,
        "url": f"{settings.backend_url}/api/v1/files/{key}",
        "thumb_url": None,
        "medium_url": None,
    }
    if parsed.purpose in DISPLAY_IMAGE_PURPOSES:
        try:
            keys = await ensure_variants_for_key(key)
            payload.update(
                image_variant_urls(
                    thumb_object_key=keys.thumb_object_key,
                    medium_object_key=keys.medium_object_key,
                )
            )
        except Exception:
            payload["thumb_url"] = None
            payload["medium_url"] = None
    return payload


def _signature_authorizes(key: str, expires: int | None, signature: str | None) -> bool:
    supplied = expires is not None or bool(signature)
    if not supplied:
        return False
    if expires is None or not signature or not signature_is_valid(key, expires, signature):
        raise ForbiddenError("Invalid download link")
    return True


@files_router.get("/{key:path}")
async def download_file(
    key: str,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    expires: int | None = None,
    signature: str | None = None,
):
    """Serve a locally stored object.

    property_image, property_video, avatar, and roommate_photo are public.
    Everything else needs the owner, an admin, or a short-lived download
    signature. When the bytes are not on disk and R2 is configured, public
    keys redirect to the public URL and private keys redirect to a presigned
    GET. Video keys are served as video/mp4, video/webm, or video/quicktime
    so a browser can play them, including Range requests.
    """
    parts = _check_key_safety(key)
    signed = _signature_authorizes(key, expires, signature)
    purpose = parts[0]
    policy = POLICIES.get(purpose)
    if policy is None or not policy.public:
        if not signed:
            user = await get_current_user(authorization=authorization, db=db)
            owner_id = parts[1] if len(parts) > 1 else None
            if user.role != "admin" and owner_id != user.id:
                raise ForbiddenError("Not allowed to access this file")

    path = object_path(key)
    if path.is_file():
        if purpose in {"id_document", "verification_evidence"}:
            return FileResponse(path, media_type=_file_media_type(path.name),
                                headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
        return FileResponse(path, media_type=_file_media_type(path.name))

    settings = get_settings()
    if policy is not None and r2_configured(settings):
        try:
            parse_object_key(key)
        except InvalidObjectKey:
            raise NotFoundError("File not found") from None
        if policy.public:
            if not settings.r2_public_base_url.strip():
                raise NotFoundError("File not found")
            return RedirectResponse(stored_object_url(key), status_code=302)
        storage = get_storage_provider()
        try:
            url = await storage.create_download_url(
                object_key=key,
                expires_in_seconds=DOWNLOAD_URL_EXPIRES_SECONDS,
                public=False,
            )
        except StorageError as exc:
            raise _storage_failure(exc) from None
        return RedirectResponse(url, status_code=302)

    raise NotFoundError("File not found")
