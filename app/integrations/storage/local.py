from __future__ import annotations

import hashlib
import hmac
import os
import time
from pathlib import Path
from urllib.parse import quote

from app.core.config import get_settings
from app.integrations.storage.base import ObjectStat, StorageProvider, UploadSlot
from app.integrations.storage.purposes import (
    UPLOAD_URL_EXPIRES_SECONDS,
    normalize_content_type,
)

# Dev-only local object store. Render's filesystem is wiped on every deploy,
# so this provider is the fallback when R2 is not configured.
_ROOT = Path(os.environ.get("FANECTO_LOCAL_STORAGE", "/tmp/fanecto_storage"))


def object_path(object_key: str) -> Path:
    return _ROOT / object_key.lstrip("/")


def _meta_path(object_key: str) -> Path:
    return _ROOT / "_meta" / object_key.lstrip("/")


def save_local_upload(object_key: str, body: bytes, content_type: str) -> None:
    path = object_path(object_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    meta = _meta_path(object_key)
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(normalize_content_type(content_type) or "application/octet-stream")


def read_local_content_type(object_key: str) -> str | None:
    meta = _meta_path(object_key)
    if not meta.is_file():
        return None
    text = meta.read_text().strip()
    return text or None


def download_signature(object_key: str, expires_at: int) -> str:
    settings = get_settings()
    message = f"{object_key}:{expires_at}".encode()
    return hmac.new(settings.session_secret.encode(), message, hashlib.sha256).hexdigest()


def signature_is_valid(object_key: str, expires_at: int, signature: str) -> bool:
    if expires_at < int(time.time()):
        return False
    expected = download_signature(object_key, expires_at)
    if len(expected) != len(signature):
        return False
    return hmac.compare_digest(expected, signature)


def build_local_download_url(object_key: str, expires_in_seconds: int) -> str:
    """Short-lived local stand-in for an R2 presigned GET.

    The files route accepts the signature so a browser can fetch a private
    object without an Authorization header, the same way it would follow a
    presigned R2 URL.
    """
    settings = get_settings()
    expires_at = int(time.time()) + expires_in_seconds
    signature = download_signature(object_key, expires_at)
    safe = quote(object_key.lstrip("/"), safe="/")
    base = settings.backend_url.rstrip("/")
    return f"{base}/api/v1/files/{safe}?expires={expires_at}&signature={signature}"


class LocalStorageProvider(StorageProvider):
    """Filesystem storage for local testing. Used when R2 settings are absent."""

    name = "local"

    def __init__(self) -> None:
        _ROOT.mkdir(parents=True, exist_ok=True)

    async def create_upload_slot(
        self,
        *,
        object_key: str,
        content_type: str,
        max_bytes: int,
        public: bool = False,
    ) -> UploadSlot:
        settings = get_settings()
        safe = object_key.lstrip("/")
        path = object_path(safe)
        path.parent.mkdir(parents=True, exist_ok=True)
        public_url = f"{settings.backend_url}/api/v1/files/{safe}" if public else None
        return UploadSlot(
            object_key=safe,
            upload_url=f"{settings.backend_url}/api/v1/uploads/local/{safe}",
            public_url=public_url,
            expires_in_seconds=UPLOAD_URL_EXPIRES_SECONDS,
            headers={"Content-Type": content_type, "X-Max-Bytes": str(max_bytes)},
            method="PUT",
        )

    async def create_download_url(
        self,
        *,
        object_key: str,
        expires_in_seconds: int = 300,
        public: bool = False,
    ) -> str:
        del public
        return build_local_download_url(object_key, expires_in_seconds)

    async def stat_object(self, *, object_key: str, public: bool) -> ObjectStat | None:
        del public
        path = object_path(object_key)
        if not path.is_file():
            return None
        return ObjectStat(size=path.stat().st_size, content_type=read_local_content_type(object_key))

    async def delete_object(self, *, object_key: str, public: bool = False) -> None:
        del public
        path = object_path(object_key)
        if path.is_file():
            path.unlink()
        meta = _meta_path(object_key)
        if meta.is_file():
            meta.unlink()

    async def get_object_bytes(
        self, *, object_key: str, public: bool, max_bytes: int
    ) -> bytes | None:
        del public
        path = object_path(object_key)
        if not path.is_file():
            return None
        size = path.stat().st_size
        if size > max_bytes:
            from app.integrations.storage.base import StorageError

            raise StorageError("Object is larger than the read limit")
        return path.read_bytes()

    async def put_object_bytes(
        self,
        *,
        object_key: str,
        body: bytes,
        content_type: str,
        public: bool = False,
    ) -> None:
        del public
        save_local_upload(object_key, body, content_type)
