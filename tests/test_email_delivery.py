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


def test_brand_template_escapes_text_and_keeps_fallback_links():
    from app.integrations.email.templates import build_email
    link = "https://fanecto.example/forgot-password#mode=reset&token=test"
    message = build_email(to="user@example.com", subject="Reset your password", body="Line one\nLine <two>",
                          category="reset", site="https://fanecto.example", link=link, first_name="<Ada>")
    assert "https://fanecto.example/brand/icon.jpg" in message.html_body
    assert "FANECTO" in message.html_body and "#a1112b" in message.html_body
    assert "Reset password" in message.html_body
    assert "Hi &lt;Ada&gt;," in message.html_body
    assert "Line &lt;two&gt;" in message.html_body and "Line <two>" not in message.html_body
    assert "mode=reset&amp;token=test" in message.html_body
    assert link in message.text_body
    assert "Manage email preferences" not in message.html_body


def test_registration_queues_one_welcome_with_verification(client, monkeypatch):
    _enable(monkeypatch)
    _, user = _register(client, "agent")
    jobs = _rows("select category,subject,body,token_id from email_jobs where user_id=?", (user["id"],))
    assert len(jobs) == 1
    category, subject, body, identifier = jobs[0]
    assert category == "verify" and subject.startswith("Welcome to Fanecto")
    assert "Thanks for joining Fanecto" in body and "24 hours" in body and identifier


def test_important_announcement_email_audience_and_consent(client, monkeypatch):
    from test_frontend_contract import _db_exec
    _enable(monkeypatch)
    token, admin = _register(client, "seeker")
    _, eligible = _register(client, "agent")
    _, opted_out = _register(client, "agent")
    _, unverified = _register(client, "agent")
    _, other_role = _register(client, "student")
    _, inactive = _register(client, "agent")
    _db_exec("update users set role='admin' where id=?", (admin["id"],))
    for person in (eligible, opted_out, other_role, inactive):
        _db_exec("update users set email_verified_at=CURRENT_TIMESTAMP where id=?", (person["id"],))
    _db_exec("update users set email_updates=0 where id=?", (opted_out["id"],))
    _db_exec("update users set account_status='banned' where id=?", (inactive["id"],))
    path = "/api/v1/admin/announcements"
    announcement = {"title": "Maintenance <notice> " + eligible["id"], "message": "We will perform maintenance.\nPlease check updates.", "audience": "agent", "confirmed": True}
    assert client.post(path, headers=_auth(token), json=announcement).json()["email_recipients"] == 0
    assert _rows("select count(*) from email_jobs where category='announcement' and subject=?", (announcement["title"],)) == [(0,)]
    response = client.post(path, headers=_auth(token), json=dict(announcement, send_email=True))
    assert response.status_code == 200, response.text
    assert response.json()["email_recipients"] >= 1
    jobs = _rows("select user_id, body, path from email_jobs where category='announcement' and subject=?", (announcement["title"],))
    assert (eligible["id"], announcement["message"], "/agent") in jobs
    assert not set(row[0] for row in jobs) & {opted_out["id"], unverified["id"], other_role["id"], inactive["id"], admin["id"]}
    assert _rows("select count(*) from notifications where user_id=? and kind='announcement' and title=?", (opted_out["id"], announcement["title"])) == [(2,)]
    monkeypatch.setattr(get_settings(), "email_transactional_enabled", False)
    assert client.post(path, headers=_auth(token), json=dict(announcement, send_email=True)).status_code == 409


@pytest.mark.asyncio
async def test_payment_copy_test_mode_and_chat_exclusion(client, monkeypatch):
    _enable(monkeypatch)
    _, user = _register(client, "student")
    from app.integrations.payments import rental_checkout
    monkeypatch.setattr(rental_checkout, "mode", lambda: "paystack_test")
    async with get_session_factory()() as db:
        def notify(title, kind):
            db.add(Notification(user_id=user["id"], kind=kind, title=title, body="Private details", link="/payments"))
        notify("Inspection payment confirmed", "inspection")
        notify("New message", "message")
        notify("Fanecto Support replied", "support")
        notify("Student replied to Fanecto Support", "support")
        await db.commit()
        assert not (await db.scalars(select(EmailJob).where(EmailJob.user_id == user["id"], EmailJob.category.in_(["activity", "payment"])))).all()
        monkeypatch.setattr(get_settings(), "email_test_events", True)
        notify("Inspection payment confirmed", "inspection")
        notify("Payment under review", "payment")
        await db.commit()
        captured = await db.scalar(select(EmailJob).where(EmailJob.user_id == user["id"], EmailJob.category == "payment"))
        assert captured.subject == "Test · Inspection payment confirmed"
        assert "not a live transaction" in captured.body and "Private details" not in captured.body
        pending = await db.scalar(select(EmailJob).where(EmailJob.user_id == user["id"], EmailJob.subject == "Test · Payment under review"))
        assert pending.category == "activity"
        monkeypatch.setattr(rental_checkout, "mode", lambda: "paystack")
        notify("Roommate payment confirmed", "roommate")
        notify("Rent payment confirmed", "rent")
        await db.commit()
        subjects = (await db.scalars(select(EmailJob.subject).where(EmailJob.user_id == user["id"], EmailJob.category == "payment"))).all()
        assert set(subjects) == {"Test · Inspection payment confirmed", "Roommate payment confirmed", "Rent payment confirmed"}
