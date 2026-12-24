"""Per-purpose upload rules.

Object keys are `{purpose}/{user_id}/{uuid}.{ext}`. The extension comes from the
allowed content type, never from a client filename.

Public objects (listing photos, property walkthrough videos, avatars,
roommate photos) go to the public bucket and are addressed as
`{R2_PUBLIC_BASE_URL}/{key}`. Everything else goes to the private bucket and
is read only through a short-lived presigned GET.

Limits are mebibytes (1024 × 1024). They are server-side: a client cannot
raise them.

| Purpose            | Bucket  | Max   | Content types                                      |
|--------------------|---------|-------|----------------------------------------------------|
| property_image     | public  | 10 MB | jpeg, png, webp                                    |
| property_video     | public  | 100 MB| mp4, webm, quicktime                               |
| avatar             | public  | 10 MB | jpeg, png, webp                                    |
| roommate_photo     | public  | 10 MB | jpeg, png, webp                                    |
| id_document        | private | 20 MB | jpeg, png, webp, pdf                               |
| inspection_photo   | private | 10 MB | jpeg, png, webp                                    |
| inspection_video   | private | 100 MB| mp4, webm, quicktime                               |
| chat_attachment    | private | 25 MB | jpeg, png, webp, gif, pdf, mp4, webm, mp3, m4a     |
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

_MB = 1024 * 1024

# Browser PUT to R2. Kept inside the 10–15 minute window.
UPLOAD_URL_EXPIRES_SECONDS = 900
# Short-lived read link for private objects.
DOWNLOAD_URL_EXPIRES_SECONDS = 300

_IMAGES = frozenset({"image/jpeg", "image/png", "image/webp"})
_VIDEOS = frozenset({"video/mp4", "video/webm", "video/quicktime"})

_EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "application/pdf": "pdf",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/webm": "weba",
    "audio/ogg": "ogg",
}


@dataclass(frozen=True)
class UploadPolicy:
    purpose: str
    public: bool
    max_bytes: int
    content_types: frozenset[str]


POLICIES: dict[str, UploadPolicy] = {
    "property_image": UploadPolicy("property_image", True, 10 * _MB, _IMAGES),
    "property_video": UploadPolicy("property_video", True, 100 * _MB, _VIDEOS),
    "avatar": UploadPolicy("avatar", True, 10 * _MB, _IMAGES),
    "roommate_photo": UploadPolicy("roommate_photo", True, 10 * _MB, _IMAGES),
    "id_document": UploadPolicy(
        "id_document", False, 20 * _MB, _IMAGES | frozenset({"application/pdf"})
    ),
    "inspection_photo": UploadPolicy("inspection_photo", False, 10 * _MB, _IMAGES),
    "inspection_video": UploadPolicy("inspection_video", False, 100 * _MB, _VIDEOS),
    "chat_attachment": UploadPolicy(
        "chat_attachment",
        False,
        25 * _MB,
        _IMAGES
        | frozenset(
            {
                "image/gif",
                "application/pdf",
                "video/mp4",
                "video/webm",
                "audio/mpeg",
                "audio/mp4",
                "audio/webm",
                "audio/ogg",
            }
        ),
    ),
}

PUBLIC_PURPOSES = frozenset(name for name, policy in POLICIES.items() if policy.public)

_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")


class InvalidObjectKey(ValueError):
    """Raised when a key is not `{purpose}/{user_id}/{uuid}[.ext]`."""


def normalize_content_type(value: str | None) -> str:
    if not value:
        return ""
    return value.split(";", 1)[0].strip().lower()


def policy_for(purpose: str) -> UploadPolicy:
    try:
        policy = POLICIES[purpose]
    except KeyError as exc:
        raise KeyError(purpose) from exc
    try:
        from app.services.platform_settings import setting

        megabytes = setting(f"uploads.{purpose}_max_mb", None)
        if megabytes:
            return UploadPolicy(policy.purpose, policy.public, int(megabytes) * _MB, policy.content_types)
    except Exception:
        return policy
    return policy


def extension_for(content_type: str) -> str:
    try:
        return _EXTENSIONS[content_type]
    except KeyError as exc:
        raise KeyError(content_type) from exc


def make_object_key(purpose: str, user_id: str, content_type: str) -> str:
    """Build a server-owned key. The caller must already have checked the type."""
    ext = extension_for(content_type)
    return f"{purpose}/{user_id}/{uuid.uuid4()}.{ext}"


@dataclass(frozen=True)
class ParsedObjectKey:
    purpose: str
    owner_id: str
    filename: str
    policy: UploadPolicy

    @property
    def key(self) -> str:
        return f"{self.purpose}/{self.owner_id}/{self.filename}"


def _is_uuid(value: str) -> bool:
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return str(parsed) == value.lower()


def parse_object_key(key: str) -> ParsedObjectKey:
    """Accept only keys this service generates.

    The filename is a uuid, optionally with one extension drawn from the
    purpose's allowed content types. Client filenames are never valid here.
    """
    if not key or key.startswith("/") or "\\" in key or "\x00" in key:
        raise InvalidObjectKey("Invalid object key")
    parts = key.split("/")
    if len(parts) != 3 or any(part in ("", ".", "..") for part in parts):
        raise InvalidObjectKey("Object key must be {purpose}/{user_id}/{uuid}")
    purpose, owner_id, filename = parts
    if not _KEY_RE.match(owner_id) or not _is_uuid(owner_id):
        raise InvalidObjectKey("Invalid object key")
    try:
        policy = policy_for(purpose)
    except KeyError:
        raise InvalidObjectKey("Invalid upload purpose")
    stem, dot, ext = filename.partition(".")
    if not _is_uuid(stem):
        raise InvalidObjectKey("Invalid object key")
    if dot:
        allowed = {_EXTENSIONS[item] for item in policy.content_types}
        if ext.lower() not in allowed or ext != ext.lower():
            raise InvalidObjectKey("Invalid object key")
    return ParsedObjectKey(purpose=purpose, owner_id=owner_id, filename=filename, policy=policy)
