from types import SimpleNamespace

import app.main as main_module


class _ConnectionContext:
    def __init__(self, *, execute_error: Exception | None = None):
        self.execute_error = execute_error
        self.released = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        self.released = True

    async def execute(self, statement):
        if self.execute_error is not None:
            raise self.execute_error
        return SimpleNamespace(scalar_one=lambda: 1)


class _Engine:
    def __init__(self, connection: _ConnectionContext):
        self.connection = connection
        self.url = SimpleNamespace(get_backend_name=lambda: "postgresql")

    def connect(self):
        return self.connection


def test_database_health_success_and_connection_released(client, monkeypatch):
    connection = _ConnectionContext()
    monkeypatch.setattr(main_module, "get_engine", lambda: _Engine(connection))

    response = client.get("/health/database")

    assert response.status_code == 200
    assert response.json() == {
        "status": "healthy",
        "database": "connected",
        "provider": "Neon PostgreSQL",
        "message": "Database connection successful",
    }
    assert connection.released is True


def test_database_health_failure_returns_503_without_leaking_details(client, monkeypatch):
    secret = "postgresql://user:SUPER_SECRET_PASSWORD@internal-host/database"
    connection = _ConnectionContext(execute_error=RuntimeError(secret))
    monkeypatch.setattr(main_module, "get_engine", lambda: _Engine(connection))

    response = client.get("/health/database")

    assert response.status_code == 503
    body = response.json()
    assert body == {
        "status": "unhealthy",
        "database": "disconnected",
        "provider": "Neon PostgreSQL",
        "message": "Database connection failed",
    }
    serialized = response.text
    assert "SUPER_SECRET_PASSWORD" not in serialized
    assert "internal-host" not in serialized
    assert "postgresql://" not in serialized
    assert secret not in serialized
    assert connection.released is True
