from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

from app.core.config import get_settings
from app.integrations.storage.base import StorageProvider, UploadSlot

# Dev-only local object store under ./storage_data
_ROOT = Path(os.environ.get("FANECTO_LOCAL_STORAGE", "/tmp/fanecto_storage"))


class LocalStorageProvider(StorageProvider):
    """Filesystem storage for local testing. Replace with R2 when credentials exist."""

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
        path = _ROOT / safe
        path.parent.mkdir(parents=True, exist_ok=True)
        # Client PUTs bytes to the backend upload endpoint in local mode
        return UploadSlot(
            object_key=safe,
            upload_url=f"{settings.backend_url}/api/v1/uploads/local/{safe}",
            public_url=f"{settings.backend_url}/api/v1/files/{safe}" if public else None,
            expires_in_seconds=3600,
            headers={"Content-Type": content_type, "X-Max-Bytes": str(max_bytes)},
        )

    async def create_download_url(self, *, object_key: str, expires_in_seconds: int = 300) -> str:
        settings = get_settings()
        return f"{settings.backend_url}/media/{quote(object_key.lstrip('/'))}"

    async def delete_object(self, *, object_key: str) -> None:
        path = _ROOT / object_key.lstrip("/")
        if path.exists():
            path.unlink()
