"""Shared pytest fixtures for Fanecto backend API tests.

IMPORTANT: the test database is chosen HERE, before `app.main` (and therefore
`app.core.config.get_settings`) is imported for the first time, so the suite
never touches the development database (`fanecto_dev.db`).

`DATABASE_URL` points at a dedicated SQLite file; `Base.metadata.create_all`
runs in the app lifespan the first time a TestClient starts.
"""

import os
from uuid import uuid4

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_fanecto.db"

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client():
    """A TestClient with application lifespan (schema creation) active."""
    with TestClient(app, client=("test-" + uuid4().hex, 50000)) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _reset_cached_settings():
    """Drop cached settings after each test.

    Storage tests toggle R2 environment variables. Clearing the cache on the
    way out, after monkeypatch has restored the environment, keeps later
    tests on local storage.
    """
    yield
    from app.core.config import get_settings
    from app.integrations.storage.factory import clear_storage_provider_cache

    get_settings.cache_clear()
    clear_storage_provider_cache()
    from app.services.platform_settings import defaults, invalidate_cache
    import json
    import sqlite3

    invalidate_cache()
    path = os.environ["DATABASE_URL"].split("///", 1)[1]
    if os.path.exists(path):
        conn = sqlite3.connect(path, timeout=10)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "platform_settings" in tables:
                conn.execute(
                    "UPDATE platform_settings SET values_json=?, updated_at=NULL, updated_by_id=NULL WHERE id='default'",
                    (json.dumps(defaults()),),
                )
                conn.commit()
        finally:
            conn.close()
