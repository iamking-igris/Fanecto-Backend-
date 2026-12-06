"""Shared pytest fixtures for Fanecto backend API tests.

IMPORTANT: the test database is chosen HERE, before `app.main` (and therefore
`app.core.config.get_settings`) is imported for the first time, so the suite
never touches the development database (`fanecto_dev.db`).

`DATABASE_URL` points at a dedicated SQLite file; `Base.metadata.create_all`
runs in the app lifespan the first time a TestClient starts.
"""

import os

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_fanecto.db"

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client():
    """A TestClient with application lifespan (schema creation) active."""
    with TestClient(app) as test_client:
        yield test_client
