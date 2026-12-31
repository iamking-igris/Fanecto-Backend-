"""Synthetic accounts only; no external email or payment calls."""
import asyncio
from types import SimpleNamespace

from app.services import security_monitor as monitor
from test_frontend_contract import _auth, _db_exec, _register


def test_login_rate_limit_persists_and_security_summary_is_admin_only(client, monkeypatch):
    token, user = _register(client, "seeker")
    admin_token, admin_user = _register(client, "seeker")
    _db_exec("UPDATE users SET role='admin' WHERE id=?", (admin_user["id"],))
    # Use a clean observation window (fixture DB is isolated from production).
    _db_exec("DELETE FROM security_counters")
    monitor._pending.clear()
    stamp = [1800000001]
    monkeypatch.setattr(monitor, "time", lambda: stamp[0])
    for _ in range(8):
        response = client.post("/api/v1/auth/login", json={"email": user["email"], "password": "wrong"})
        assert response.status_code == 401, response.text
    # Dropping an in-process cache must not reset durable rate reservations.
    monitor._blocked.clear()
    response = client.post("/api/v1/auth/login", json={"email": user["email"], "password": "secret123"},
                           headers={"X-Forwarded-For": "198.51.100.12"})
    assert response.status_code == 429, response.text
    assert int(response.headers["Retry-After"]) > 0
    assert response.json()["error"]["code"] == "rate_limited"
    path = "/api/v1/admin/security-monitoring"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=_auth(token)).status_code == 403
    response = client.get(path, headers=_auth(admin_token))
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    data = response.json()
    assert data["totals"]["login_failed"] == 8
    assert data["totals"]["login_throttled"] == 1
    assert data["totals"]["api_forbidden"] >= 1
    assert user["email"] not in response.text
    assert "secret123" not in response.text
    assert "198.51.100.12" not in response.text
    # Automatic recovery on next window; not a permanent account lockout.
    stamp[0] += 300
    assert client.post("/api/v1/auth/login", json={"email": user["email"], "password": "secret123"}).status_code == 200


def test_registration_throttle_and_invalid_password_bound(client, monkeypatch):
    monkeypatch.setitem(monitor.LIMITS, "register", (2, 60))
    _register(client, "seeker")
    _register(client, "seeker")
    response = client.post("/api/v1/auth/register", json={
        "email": "new-synthetic@example.com", "password": "synthetic123",
        "first_name": "Synthetic", "last_name": "Account", "role": "seeker",
    })
    assert response.status_code == 429
    rejected = client.post("/api/v1/auth/login", json={"email": "new-synthetic@example.com", "password": "x"*129})
    assert rejected.status_code == 422
    assert "x"*129 not in rejected.text
    assert "new-synthetic@example.com" not in rejected.text


def test_account_wide_budget_is_shared_across_sources(client, monkeypatch):
    # Test the reservation layer directly to avoid unnecessary password hashing.
    monkeypatch.setattr(monitor, "time", lambda: 1800000600)
    from uuid import uuid4
    identity = str(uuid4()) + "@example.com"
    async def exercise():
        for i in range(30):
            await monitor.reserve(SimpleNamespace(client=SimpleNamespace(host=f"test-source-{i}")), "login", identity)
        try:
            await monitor.reserve(SimpleNamespace(client=SimpleNamespace(host="new-source")), "login", identity.upper())
        except monitor.RateLimited as error:
            assert error.retry_after == 300
        else:
            raise AssertionError("Account-wide budget not enforced")
    asyncio.run(exercise())

def test_concurrent_reservations_do_not_overshoot(client, monkeypatch):
    monkeypatch.setattr(monitor, "time", lambda: 1800000900)
    from uuid import uuid4
    nonce = uuid4().hex
    request = SimpleNamespace(client=SimpleNamespace(host="concurrency-" + nonce))

    async def attempt():
        try:
            await monitor.reserve(request, "login", nonce + "@example.com")
            return True
        except monitor.RateLimited:
            return False

    async def exercise():
        accepted = await asyncio.gather(*(attempt() for _ in range(12)))
        assert sum(accepted) == 8

    asyncio.run(exercise())
