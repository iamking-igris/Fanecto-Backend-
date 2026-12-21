"""Exercise inspector payout setup through HTTP routes and a fake Paystack server.
No real bank accounts, credentials, external requests or transfers are used.
"""
import json

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.endpoints import payouts as p
from app.core.exceptions import FanectoError, fanecto_error_handler
from app.core.security import hash_password


@pytest.mark.asyncio
async def test_inspector_payout_setup_http(monkeypatch):
    settings = p.get_settings()
    monkeypatch.setattr(settings, "environment", "staging")
    monkeypatch.setattr(settings, "payout_test_enabled", True)
    monkeypatch.setattr(settings, "payment_secret_key", "sk_test_fixture")
    monkeypatch.setattr(p, "_directory", {})
    monkeypatch.setattr(p, "_attempts", p.defaultdict(p.deque))
    calls = []
    scenario = {"reject_recipient": False}
    account_number = "1000000001"

    def gateway(request):
        assert request.headers["Authorization"] == "Bearer sk_test_fixture"
        path = request.url.path
        calls.append(path)
        if path == "/bank":
            return httpx.Response(200, json={"status": True, "data": [
                {"active": True, "code": "057", "name": "Zenith Bank"},
                {"active": False, "code": "999", "name": "Inactive"},
            ]})
        if path == "/bank/resolve":
            assert request.url.params["bank_code"] == "057"
            number = request.url.params["account_number"]
            if number != account_number:
                return httpx.Response(400, json={"status": False, "message": "private details not forwarded"})
            return httpx.Response(200, json={"status": True, "data": {
                "account_name": "John Doe", "account_number": number,
            }})
        assert path == "/transferrecipient"  # no transfer may ever be submitted
        body = json.loads(request.content)
        assert body == {"type": "nuban", "currency": "NGN", "name": "John Doe",
                        "account_number": account_number, "bank_code": "057"}
        if scenario["reject_recipient"]:
            return httpx.Response(400, json={"status": False, "message": "private details not forwarded"})
        return httpx.Response(201, json={"status": True, "data": {
            "domain": "test", "active": True, "recipient_code": "RCP_example",
            "details": {"account_number": account_number, "bank_code": "057"},
        }})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(p.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(gateway), **kw))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(p.Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as db:
            user = p.User(id="inspector", role="inspector", email="inspector@example.test",
                          display_name="Test Inspector", password_hash=hash_password("fixture-password"))
            db.add(user)
            await db.commit()
        app = FastAPI()
        app.include_router(p.router, prefix="/api/v1")
        app.add_exception_handler(FanectoError, fanecto_error_handler)

        async def viewer():
            return user

        async def database():
            async with factory() as db:
                try:
                    yield db
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise

        app.dependency_overrides[p.get_current_user] = viewer
        app.dependency_overrides[p.get_db] = database
        async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            root = "/api/v1/payouts"
            assert (await client.get(root + "/me")).json()["account"] is None
            assert (await client.get(root + "/banks")).json() == [{"code": "057", "name": "Zenith Bank"}]
            details = {"bank": "057", "number": account_number}
            invalid = await client.post(root + "/resolve", json={**details, "number": "1000000002"})
            assert invalid.status_code == 422
            assert "1000000001" in invalid.json()["detail"]
            assert "private details" not in invalid.text
            verified = await client.post(root + "/resolve", json=details)
            assert verified.status_code == 200
            assert verified.json()["name"] == "John Doe"
            body = {**details, "proof": verified.json()["proof"], "password": "fixture-password", "consent": True}
            before = list(calls)
            wrong_password = await client.put(root + "/account", json={**body, "password": "wrong"})
            assert wrong_password.status_code == 403
            assert "Incorrect Fanecto password" in wrong_password.text
            assert calls == before
            unexpired_before = list(calls)
            expired = await client.put(root + "/account", json={**body, "proof": "1000000000.fake"})
            assert expired.status_code == 409
            assert calls == unexpired_before
            scenario["reject_recipient"] = True
            rejected = await client.put(root + "/account", json=body)
            assert rejected.status_code == 502
            assert "private details" not in rejected.text
            assert (await client.get(root + "/me")).json()["account"] is None
            scenario["reject_recipient"] = False
            saved = await client.put(root + "/account", json=body)
            assert saved.status_code == 200, saved.text
            assert saved.json()["last4"] == "0001"
            assert account_number not in saved.text
            assert "RCP_example" not in saved.text
            mine = (await client.get(root + "/me")).json()
            assert mine["mode"] == "test" and mine["account"] == saved.json() and mine["history"] == []
            assert "/transfer" not in calls
            async with factory() as db:
                assert await db.get(p.Destination, user.id) is not None
                assert await db.get(p.LiveDestination, user.id) is None
                assert (await db.scalars(p.select(p.Transfer))).all() == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "network", "503", "429", "200_rejected", "recipient"])
async def test_transient_lookup_retry_and_safe_errors(monkeypatch, caplog, failure):
    from fastapi import HTTPException

    settings = p.get_settings()
    monkeypatch.setattr(settings, "environment", "staging")
    monkeypatch.setattr(settings, "payout_test_enabled", True)
    monkeypatch.setattr(settings, "payment_secret_key", "sk_test_fixture")
    monkeypatch.setattr(p, "RESOLVE_BACKOFF", 0)
    calls = []

    def gateway(request):
        calls.append(request.url.path)
        if failure == "timeout" and len(calls) == 1:
            raise httpx.ReadTimeout("private upstream message", request=request)
        if failure == "network" and len(calls) == 1:
            raise httpx.ConnectError("private upstream message", request=request)
        if failure == "503":
            return httpx.Response(503, json={"status": False, "message": "private upstream message"})
        if failure == "429":
            return httpx.Response(429, json={"status": False})
        if failure == "200_rejected":
            return httpx.Response(200, json={"status": False, "message": "private upstream message"})
        if failure == "recipient":
            assert request.method == "POST"
            return httpx.Response(503, json={"status": False})
        assert request.method == "GET"
        assert request.url.params["bank_code"] == "057"
        return httpx.Response(200, json={"status": True, "data": {
            "account_name": "John Doe", "account_number": "1000000001",
        }})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(p.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(gateway), **kw))
    if failure in {"timeout", "network"}:
        result = await p.pay("bank/resolve", params={"bank_code": "057", "account_number": "1000000001"})
        assert result["data"]["account_name"] == "John Doe"
        assert calls == ["/bank/resolve", "/bank/resolve"]
    else:
        with pytest.raises(HTTPException) as error:
            if failure == "recipient":
                await p.pay("transferrecipient", {"account_number": "1000000001"})
            else:
                await p.pay("bank/resolve", params={"bank_code": "057", "account_number": "1000000001"})
        assert error.value.status_code == (429 if failure == "429" else 502)
        assert len(calls) == (2 if failure == "503" else 1)
        if failure == "503":
            assert error.value.detail == {"code": "payout_resolve_upstream"}
        if failure == "200_rejected":
            assert error.value.detail == {"code": "payout_resolve_response"}
        assert "private upstream message" not in str(error.value.detail)
    assert "private upstream message" not in caplog.text
    assert "1000000001" not in caplog.text
    assert "sk_test_fixture" not in caplog.text


@pytest.mark.asyncio
async def test_persistent_timeout_never_produces_verification(monkeypatch):
    from fastapi import HTTPException

    settings = p.get_settings()
    monkeypatch.setattr(settings, "environment", "staging")
    monkeypatch.setattr(settings, "payout_test_enabled", True)
    monkeypatch.setattr(settings, "payment_secret_key", "sk_test_fixture")
    monkeypatch.setattr(p, "RESOLVE_BACKOFF", 0)
    calls = []

    def gateway(request):
        calls.append(request.url.path)
        raise httpx.ReadTimeout("unavailable", request=request)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(p.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(gateway), **kw))
    with pytest.raises(HTTPException) as err:
        await p.pay("bank/resolve", params={"bank_code": "057", "account_number": "1000000001"})
    assert err.value.status_code == 504
    assert err.value.detail == {"code": "payout_resolve_timeout"}
    assert calls == ["/bank/resolve", "/bank/resolve"]
