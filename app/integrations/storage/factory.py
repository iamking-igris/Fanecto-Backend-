from __future__ import annotations

import hashlib

from app.core.config import Settings, get_settings
from app.integrations.storage.base import StorageProvider
from app.integrations.storage.local import LocalStorageProvider
from app.integrations.storage.purposes import PUBLIC_PURPOSES

_cached_provider: StorageProvider | None = None
_cached_fingerprint: str | None = None


def r2_configured(settings: Settings | None = None) -> bool:
    """True when the credentials and an endpoint source are all present.

    Bucket names default to fanecto-private and fanecto-public, so they count
    as present unless explicitly blanked. R2_PUBLIC_BASE_URL is not required
    to select this provider; public uploads fail clearly until it is set.
    """
    settings = settings or get_settings()
    if not settings.r2_access_key_id.strip():
        return False
    if not settings.r2_secret_access_key.strip():
        return False
    if not settings.r2_bucket_name.strip():
        return False
    if not settings.r2_public_bucket_name.strip():
        return False
    if not (settings.r2_endpoint_url.strip() or settings.r2_account_id.strip()):
        return False
    return True


def clear_storage_provider_cache() -> None:
    global _cached_provider, _cached_fingerprint
    _cached_provider = None
    _cached_fingerprint = None


def _fingerprint(settings: Settings) -> str:
    # Hash so the cache key is not a second copy of the secret.
    material = "\n".join(
        (
            settings.r2_access_key_id.strip(),
            settings.r2_secret_access_key,
            settings.r2_bucket_name.strip(),
            settings.r2_public_bucket_name.strip(),
            settings.r2_account_id.strip(),
            settings.r2_endpoint_url.strip(),
            settings.r2_public_base_url.strip(),
        )
    )
    return hashlib.sha256(material.encode()).hexdigest()


def get_storage_provider() -> StorageProvider:
    global _cached_provider, _cached_fingerprint
    settings = get_settings()
    fingerprint = _fingerprint(settings)
    if _cached_provider is not None and _cached_fingerprint == fingerprint:
        return _cached_provider
    if r2_configured(settings):
        from app.integrations.storage.r2 import R2StorageProvider

        provider: StorageProvider = R2StorageProvider(settings)
    else:
        provider = LocalStorageProvider()
    _cached_provider = provider
    _cached_fingerprint = fingerprint
    return provider


def stored_object_url(object_key: str) -> str:
    """Stable URL for an object key.

    Public objects on R2 use R2_PUBLIC_BASE_URL. Every other key keeps the
    files route, which serves local bytes in development.
    """
    settings = get_settings()
    purpose = object_key.split("/", 1)[0] if object_key else ""
    base = settings.r2_public_base_url.strip().rstrip("/")
    if purpose in PUBLIC_PURPOSES and r2_configured(settings) and base:
        return f"{base}/{object_key.lstrip('/')}"
    backend = settings.backend_url.rstrip("/")
    return f"{backend}/api/v1/files/{object_key.lstrip('/')}"
