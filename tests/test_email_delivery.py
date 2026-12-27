"""Email flows never contact the real provider in tests."""
import os
import sqlite3
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from app.core.config import get_settings
from app.database.session import get_session_factory
from app.services import email_delivery
from app.models.email import AccountEmailToken, EmailJob
from app.models.platform import Notification
from app.models.user import User
from sqlalchemy import select, update
from test_frontend_contract import _auth, _register

ROOT = "/api/v1/auth"


def _enable(monkeypatch):
    settings = get_settings()
    # Use a real-looking but fake configuration and intercept sending.
    monkeypatch.setattr(settings, "email_enabled", True)
    monkeypatch.setattr(settings, "email_provider", "resend")
    monkeypatch.setattr(settings, "email_api_key", "fake-test-key")
    monkeypatch.setattr(settings, "session_secret", "test-secret-for-email-only-12345")
    monkeypatch.setattr(settings, "frontend_url", "https://fanecto.example")
    messages = []
    class Sender:
        async def send(self, message):
            messages.append(message)
    monkeypatch.setattr(email_delivery, "get_email_provider", lambda: Sender())
    return messages


def _rows(sql, params=()):
    with sqlite3.connect(os.environ["DATABASE_URL"].split("///", 1)[1]) as db:
        return db.execute(sql, params).fetchall()


def test_password_recovery_and_verification(client, monkeypatch):
    messages = _enable(monkeypatch)
    token, user = _register(client, "student")
    headers = _auth(token)
    assert client.get(ROOT + "/email/preferences", headers=headers).json() == {"enabled": True, "verified": False, "available": True}
    rows = _rows("select id,token_hash from account_email_tokens where user_id=? and purpose='verify'", (user["id"],))
    assert len(rows) == 1
    identifier, stored = rows[0]
    verify = email_delivery.account_token_value(identifier, "verify")
    assert stored != verify
    assert client.post(ROOT + "/email/verify", json={"token": verify}).status_code == 200
    assert client.post(ROOT + "/email/verify", json={"token": verify}).status_code == 422
    assert client.get(ROOT + "/email/preferences", headers=headers).json()["verified"]
    unknown = client.post(ROOT + "/password/forgot", json={"email": "missing@example.com"})
    requested = client.post(ROOT + "/password/forgot", json={"email": user["email"]})
    assert unknown.json() == requested.json() and requested.status_code == 200
    client.post(ROOT + "/password/forgot", json={"email": user["email"]})
    ids = _rows("select id,token_hash from account_email_tokens where user_id=? and purpose='reset'", (user["id"],))
    assert len(ids) == 1
    reset = email_delivery.account_token_value(ids[0][0], "reset")
    assert client.post(ROOT + "/password/reset", json={"token": reset + "x", "new_password": "newpass123"}).status_code == 422
    assert client.post(ROOT + "/password/reset", json={"token": reset, "new_password": "newpass123"}).status_code == 200
    assert client.post(ROOT + "/password/reset", json={"token": reset, "new_password": "otherpass123"}).status_code == 422
    assert client.get(ROOT + "/me", headers=headers).status_code == 401
    assert client.post(ROOT + "/login", json={"email": user["email"], "password": "secret123"}).status_code == 401
    assert client.post(ROOT + "/login", json={"email": user["email"], "password": "newpass123"}).status_code == 200
    assert not messages  # API requests enqueue; never send synchronously.


def test_disabled_email_returns_unavailable(client):
    assert client.post(ROOT + "/password/forgot", json={"email": "missing@example.com"}).status_code == 503


@pytest.mark.asyncio
async def test_outbox_delivery_retry_preference_and_privacy(client, monkeypatch):
    messages = _enable(monkeypatch)
    _, user = _register(client, "landlord")
    async with get_session_factory()() as db:
        await db.execute(update(EmailJob).where(EmailJob.status == "pending").values(status="skipped"))
        person = await db.get(User, user["id"])
        person.email_verified_at = email_delivery.now()
        db.add(Notification(user_id=person.id, kind="agreement", title="New agreement", body="Confidential details", link="/landlord/agreements"))
        await db.commit()
        job = await db.scalar(select(EmailJob).where(EmailJob.user_id == person.id, EmailJob.subject == "New agreement"))
        assert job and "Confidential" not in job.body
        assert await email_delivery.deliver_one(db)
        await db.commit()
        assert len(messages) == 1
        assert messages[0].idempotency_key == job.id
        assert "https://fanecto.example/landlord/agreements" in messages[0].text_body
        person.email_updates = False
        db.add(Notification(user_id=person.id, kind="agreement", title="Another agreement", body="Private"))
        await db.commit()
        assert await email_delivery.deliver_one(db)
        await db.commit()
        assert len(messages) == 1
        await email_delivery.issue_link(db, person, "reset")
        await db.commit()
        assert await email_delivery.deliver_one(db)
        await db.commit()
        assert len(messages) == 2  # security email unaffected by preferences
        url = next(line for line in messages[-1].text_body.splitlines() if line.startswith("https://"))
        fragment = parse_qs(urlsplit(url).fragment)
        assert fragment["mode"] == ["reset"]
        token = fragment["token"][0]
        assert not await db.scalar(select(AccountEmailToken).where(AccountEmailToken.token_hash == token))
        assert "token=" not in urlsplit(url).query

        # Retry a failed provider send without marking the job delivered.
        class FailedSender:
            async def send(self, message):
                raise RuntimeError("temporary")
        monkeypatch.setattr(email_delivery, "get_email_provider", lambda: FailedSender())
        email_delivery.enqueue(db, person.id, "security", "Security update", "Sign in to review.")
        await db.commit()
        assert await email_delivery.deliver_one(db)
        await db.commit()
        failed = await db.scalar(select(EmailJob).where(EmailJob.user_id == person.id, EmailJob.subject == "Security update"))
        assert failed.status == "pending" and failed.attempts == 1 and failed.sent_at is None


def test_oauth_only_recovery_is_private_and_queued(client, monkeypatch):
    _enable(monkeypatch)
    _, user = _register(client, "student")
    with sqlite3.connect(os.environ["DATABASE_URL"].split("///", 1)[1]) as conn:
        conn.execute("update users set password_hash=null where id=?", (user["id"],))
    response = client.post(ROOT + "/password/forgot", json={"email": user["email"].upper()})
    unknown = client.post(ROOT + "/password/forgot", json={"email": "missing@example.com"})
    assert response.status_code == 200 and response.json() == unknown.json()
    jobs = _rows("select subject,token_id from email_jobs where user_id=? and category='security'", (user["id"],))
    assert jobs == [("Sign in to Fanecto", None)]
    client.post(ROOT + "/password/forgot", json={"email": user["email"]})
    assert _rows("select count(*) from email_jobs where user_id=? and category='security'", (user["id"],)) == [(1,)]


def test_configuration_diagnostic_does_not_expose_secrets(monkeypatch):
    from app.integrations.email.factory import email_config_issues
    _enable(monkeypatch)
    assert email_config_issues() == []
    monkeypatch.setattr(get_settings(), "email_api_key", " ")
    assert email_config_issues() == ["EMAIL_API_KEY"]
