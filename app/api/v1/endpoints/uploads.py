import mimetypes
import uuid

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import get_settings
from app.core.exceptions import ForbiddenError, NotFoundError, ValidationAppError
from app.database.session import get_db
from app.integrations.storage.factory import get_storage_provider
from app.integrations.storage.local import _ROOT
from app.models.user import User

router = APIRouter(prefix="/uploads", tags=["uploads"])
files_router = APIRouter(prefix="/files", tags=["files"])

ALLOWED_PURPOSES = {"property_image", "avatar", "inspection_photo", "chat_attachment", "id_document"}
PUBLIC_PURPOSES = {"property_image", "avatar"}
DEFAULT_MAX_BYTES = 5_000_000
HARD_MAX_BYTES = 25_000_000


def _check_key_safety(key: str) -> list[str]:
    """Reject path escapes; return the key's segments."""
    if not key or key.startswith("/") or "\\" in key:
        raise ValidationAppError("Invalid object key")
    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValidationAppError("Invalid object key")
    return parts


class UploadRequest(BaseModel):
    purpose: str = Field(description="property_image|avatar|inspection_photo|chat_attachment|id_document")
    content_type: str = "image/jpeg"
    max_bytes: int = Field(default=5_000_000, le=25_000_000)


@router.post("/presign")
async def presign_upload(
    body: UploadRequest,
    user: User = Depends(get_current_user),
):
    storage = get_storage_provider()
    public = body.purpose in {"property_image", "avatar"}
    key = f"{body.purpose}/{user.id}/{uuid.uuid4()}"
    slot = await storage.create_upload_slot(
        object_key=key,
        content_type=body.content_type,
        max_bytes=body.max_bytes,
        public=public,
    )
    return {
        "provider": storage.name,
        "object_key": slot.object_key,
        "upload_url": slot.upload_url,
        "public_url": slot.public_url,
        "expires_in_seconds": slot.expires_in_seconds,
        "headers": slot.headers,
        "note": "Local storage until R2 credentials are configured.",
    }


@router.api_route("/local/{key:path}", methods=["PUT", "POST"])
async def upload_local_file(
    key: str,
    request: Request,
    user: User = Depends(get_current_user),
    x_max_bytes: str | None = Header(default=None, alias="X-Max-Bytes"),
):
    """Receive raw upload bytes for a presigned local-storage slot."""
    parts = _check_key_safety(key)
    if len(parts) != 3:
        raise ValidationAppError("Object key must be {purpose}/{user_id}/{uuid}")
    purpose, owner_id, _ = parts
    if purpose not in ALLOWED_PURPOSES:
        raise ValidationAppError(f"Invalid upload purpose: {purpose}")
    if owner_id != user.id:
        # admins may upload as themselves only — key user must equal caller
        raise ForbiddenError("Cannot upload to another user's object key")

    limit = DEFAULT_MAX_BYTES
    if x_max_bytes is not None:
        try:
            limit = int(x_max_bytes.strip())
        except ValueError as exc:
            raise ValidationAppError("Invalid X-Max-Bytes header") from exc
        if limit < 1:
            raise ValidationAppError("Invalid X-Max-Bytes header")
    limit = min(limit, HARD_MAX_BYTES)

    body = await request.body()
    if len(body) > limit:
        raise ValidationAppError("File too large")

    # Store bytes as-is under the storage provider's root (Content-Type respected
    # by writing the body verbatim — no re-encoding).
    path = _ROOT / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)

    settings = get_settings()
    return {
        "ok": True,
        "object_key": key,
        "url": f"{settings.backend_url}/api/v1/files/{key}",
    }


@files_router.get("/{key:path}")
async def download_file(
    key: str,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    """Serve an uploaded object. property_image/avatar are public; everything
    else requires auth and ownership (admin bypass)."""
    parts = _check_key_safety(key)
    purpose = parts[0]
    if purpose not in PUBLIC_PURPOSES:
        user = await get_current_user(authorization=authorization, db=db)
        owner_id = parts[1] if len(parts) > 1 else None
        if user.role != "admin" and owner_id != user.id:
            raise ForbiddenError("Not allowed to access this file")

    path = _ROOT / key
    if not path.is_file():
        raise NotFoundError("File not found")
    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type)
