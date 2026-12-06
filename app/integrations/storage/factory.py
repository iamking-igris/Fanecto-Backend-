from __future__ import annotations

from app.core.config import get_settings
from app.integrations.storage.base import StorageProvider
from app.integrations.storage.local import LocalStorageProvider


def get_storage_provider() -> StorageProvider:
    settings = get_settings()
    if settings.r2_access_key_id and settings.r2_secret_access_key and settings.r2_bucket_name:
        # Placeholder: implement R2StorageProvider when credentials are set.
        # Returning local keeps the app runnable without R2.
        return LocalStorageProvider()
    return LocalStorageProvider()
