"""Public contact and admin mail workflow; provider always stubbed."""
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.api.v1.endpoints import contact
from app.integrations.email.resend import EmailProviderError
from test_frontend_contract import _auth, _db_exec, _register


@pytest.fixture(autouse=True)
def reset_limiter():
    contact._requests.clear()
    yield
    contact._requests.clear()


@pytest.fixture
def admin(client):
    token, user = _register(client, "seeker")
    _db_exec("UPDATE users SET role='admin' WHERE id=?", (user["id"],))
    return _auth(token)


def create_enquiry(client, admin, **changes):
    topic = "Contact test " + uuid4().hex
    data = {"name": "Synthetic Visitor", "email": "visitor@example.com", "topic": topic,
            "message": "I have a housing question.", **changes}
    response = client.post("/api/v1/contact", json=data)
    assert response.status_code == 201, response.text
    assert response.json() == {"ok": True}
    found = client.get("/api/v1/admin/contact", params={"q": data["topic"]}, headers=admin)
    assert found.status_code == 200, found.text
    assert found.json()["total"] == 1
    return found.json()["items"][0]


def test_contact_submission_and_private_reply_history(client, admin, monkeypatch):
    provider = AsyncMock()
    monkeypatch.setattr(contact, "email_ready", lambda: True)
    monkeypatch.setattr(contact, "get_email_provider", lambda: provider)
    row = create_enquiry(client, admin)
    assert row["status"] == "new"
    provider.send.assert_not_called()
    path = "/api/v1/admin/contact/" + row["id"]
    token, _ = _register(client, "seeker")
    for headers in ({}, _auth(token)):
        expected = 401 if not headers else 403
        assert client.get("/api/v1/admin/contact", headers=headers).status_code == expected
        assert client.get(path, headers=headers).status_code == expected
        assert client.post(path + "/reply", headers=headers, json={"request_id": str(uuid4()), "body": "Hello"}).status_code == expected
    request = {"request_id": str(uuid4()), "body": "Thank you! <script>test</script>\nHere is our reply."}
    response = client.post(path + "/reply", headers=admin, json=request)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "sent"
    assert response.json()["sent_at"]
    email = provider.send.call_args.args[0]
    assert email.to == "visitor@example.com"
    assert email.subject == "Re: " + row["topic"]
    assert request["body"] in email.text_body
    assert "<script>" not in email.html_body
    assert "&lt;script&gt;" in email.html_body
    assert "/brand/icon.jpg" in email.html_body
    duplicate = client.post(path + "/reply", headers=admin, json=request)
    assert duplicate.json()["id"] == response.json()["id"]
    provider.send.assert_awaited_once()
    assert client.post(path + "/reply", headers=admin, json={**request, "body": "Different"}).status_code == 409
    detail = client.get(path, headers=admin).json()
    assert detail["status"] == "replied"
    assert len(detail["replies"]) == 1
    assert client.get("/api/v1/admin/contact", params={"q": row["topic"], "status": "replied"}, headers=admin).json()["total"] == 1
    assert client.get("/api/v1/admin/contact", params={"q": row["topic"], "status": "new"}, headers=admin).json()["total"] == 0


def test_invalid_and_rate_limited_contact(client, admin):
    base = {"name": "Test Visitor", "email": "visitor@example.com", "topic": "Test topic", "message": "Test message"}
    for changes in ({"email": "bad"}, {"message": "   "}, {"topic": "Hi\r\nBcc: bad@example.com"}, {"message": "x" * 5001}):
        assert client.post("/api/v1/contact", json={**base, **changes}).status_code == 422
    for _ in range(8):
        assert client.post("/api/v1/contact", json=base).status_code == 201
    assert client.post("/api/v1/contact", json=base).status_code == 429


def test_provider_failure_and_unconfirmed_reply(client, admin, monkeypatch):
    row = create_enquiry(client, admin)
    path = "/api/v1/admin/contact/" + row["id"]
    req = {"request_id": str(uuid4()), "body": "Synthetic reply"}
    monkeypatch.setattr(contact, "email_ready", lambda: False)
    assert client.post(path + "/reply", headers=admin, json=req).status_code == 503
    assert client.get(path, headers=admin).json()["replies"] == []
    provider = AsyncMock()
    monkeypatch.setattr(contact, "email_ready", lambda: True)
    monkeypatch.setattr(contact, "get_email_provider", lambda: provider)
    provider.send.side_effect = EmailProviderError(422)
    response = client.post(path + "/reply", headers=admin, json=req)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "failed"
    provider.send.side_effect = httpx.ReadTimeout("Synthetic timeout")
    req = {**req, "request_id": str(uuid4())}
    assert client.post(path + "/reply", headers=admin, json=req).json()["status"] == "unknown"
    assert client.post(path + "/reply", headers=admin, json=req).json()["status"] == "unknown"
    assert provider.send.await_count == 2
    row = client.get(path, headers=admin).json()
    assert row["status"] == "new"
    assert len(row["replies"]) == 2
