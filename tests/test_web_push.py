import os
import uuid
from hashlib import sha256
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.database.base import Base
from app.models.platform import Notification
from app.models.messaging import Conversation, ConversationParticipant, Message
from app.models.push import PushJob, PushSubscription
from app.models.user import User
from app.services import push_delivery as push
from scripts.generate_web_push_keys import encode

PATH = "/api/v1/notifications/push"


def keys():
    key = ec.generate_private_key(ec.SECP256R1())
    return {"p256dh": encode(key.public_key().public_bytes(serialization.Encoding.X962,
                                                            serialization.PublicFormat.UncompressedPoint)),
            "auth": encode(os.urandom(16))}


def register(client, role="student"):
    r = client.post("/api/v1/auth/register", json={"email": f"push-{uuid.uuid4().hex}@test.fanecto",
                    "password": "secret123", "role": role, "first_name": "Push", "last_name": "Test"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_vapid_and_endpoint_validation():
    key = ec.generate_private_key(ec.SECP256R1())
    pub = encode(key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    private = encode(key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    assert push.valid_vapid(pub, private, "mailto:support@fanecto.com")
    assert not push.valid_vapid(pub, "bad", "mailto:support@fanecto.com")
    assert not push.valid_vapid(pub, private, "invalid")
    for endpoint in ["http://fcm.googleapis.com/send/a", "https://localhost/x",
                     "https://fcm.googleapis.com.evil.test/send", "https://fcm.googleapis.com@evil.test/x",
                     "https://fcm.googleapis.com:123/x", "https://fcm.googleapis.com/x#fragment"]:
        assert not push.valid_endpoint(endpoint)
    assert push.valid_endpoint("https://fcm.googleapis.com/fcm/send/example")
    assert push.valid_endpoint("https://web.push.apple.com/example")


def test_opt_in_permissions_isolation_and_test_cooldown(client, monkeypatch):
    alice, bob = register(client), register(client, "landlord")
    assert client.get(PATH + "/config").status_code == 401
    assert client.get(PATH + "/config", headers=alice).json() == {"available": False, "public_key": None, "device": None}
    monkeypatch.setattr(push, "ready", lambda: True)
    data = {"endpoint": "https://fcm.googleapis.com/fcm/send/" + uuid.uuid4().hex, "keys": keys()}
    bad = {**data, "endpoint": "https://127.0.0.1/secret"}
    assert client.post(PATH + "/subscribe", headers=alice, json=bad).status_code == 422
    assert client.post(PATH + "/subscribe", headers=alice, json={**data, "keys": {"auth": "x", "p256dh": "x"}}).status_code == 422
    r = client.post(PATH + "/subscribe", headers=alice, json=data)
    assert r.status_code == 200, r.text
    device = r.json()
    assert set(device) == {"id", "messages", "activity", "announcements"}
    route = PATH + "/subscriptions/" + device["id"]
    assert client.post(PATH + "/subscribe", headers=alice, json=data).json() == device
    assert client.post(PATH + "/subscribe", headers=bob, json=data).status_code == 409
    assert client.get(PATH + "/config", headers=bob, params={"device_id": device["id"]}).json()["device"] is None
    assert client.patch(route, headers=bob, json={"messages": False}).status_code == 404
    assert client.delete(route, headers=bob).status_code == 404
    assert client.patch(route, headers=alice, json={"messages": False, "activity": True, "announcements": False}).json()["messages"] is False
    result = client.post(route + "/test", headers=alice).json()
    assert result["queued"] is True
    status_route = route + "/test/" + result["job_id"]
    assert client.get(status_route, headers=alice).json() == {"status": "pending", "attempts": 0}
    assert client.get(status_route, headers=bob).status_code == 404
    assert client.post(route + "/test", headers=alice).status_code == 429
    assert client.delete(route, headers=alice).json() == {"ok": True}
    assert client.get(PATH + "/config", headers=alice, params={"device_id": device["id"]}).json()["device"] is None


@pytest.mark.asyncio
async def test_transactional_queue_privacy_preferences_and_retry(monkeypatch):
    monkeypatch.setattr(push, "ready", lambda: True)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        alice = User(id=str(uuid.uuid4()), role="student", email="a@test.com", display_name="A")
        bob = User(id=str(uuid.uuid4()), role="agent", email="b@test.com", display_name="B")
        db.add_all([alice, bob])
        await db.flush()
        def subscribe(user, **opts):
            endpoint = "https://fcm.googleapis.com/send/" + uuid.uuid4().hex
            return PushSubscription(id=str(uuid.uuid4()), user_id=user.id, endpoint_hash=sha256(endpoint.encode()).hexdigest(),
                       endpoint=endpoint, **keys(), auth_version=user.auth_version, created_at=push.now(), **opts)
        a = subscribe(alice)
        b = subscribe(bob, announcements=False)
        db.add_all([a,b])
        await db.commit()
        db.add(Notification(user_id=alice.id, title="Private account details", body="Secret data", kind="payment", link="/payments"))
        db.add(Notification(user_id=bob.id, title="Announcement", body="Private announcement", kind="announcement"))
        await db.flush()
        conv = Conversation(id="conversation1", context="rental")
        db.add(conv)
        await db.flush()
        msg = Message(conversation_id=conv.id, sender_id=alice.id, kind="text", body="Hello, is the apartment available?")
        db.add_all([msg, ConversationParticipant(conversation_id=conv.id, user_id=alice.id),
                    ConversationParticipant(conversation_id=conv.id, user_id=bob.id)])
        await db.flush()
        await push.queue_message(db, [alice.id, bob.id], alice.id, conv.id, msg.id)
        await db.commit()
        jobs = list(await db.scalars(select(PushJob)))
        assert len(jobs) == 2
        payment = next(j for j in jobs if j.user_id == alice.id)
        message = next(j for j in jobs if j.user_id == bob.id)
        assert payment.title == "Payment update"
        assert "Secret" not in payment.body
        assert message.title == "New message" and message.path == "/agent/messages?c=conversation1"
        assert message.body == "You have a new message on Fanecto."
        assert message.tag == "chat-message-" + msg.id
        delivery = await push.resolve_chat_job(db, message, bob)
        assert delivery.title == "A" and delivery.body == "Hello, is the apartment available?"
        assert delivery.tag == "chat-conversation1" and delivery.path == "/agent/messages?c=conversation1"
        assert await push.resolve_chat_job(db, message, alice) is None
        db.add(Notification(user_id=alice.id, title="Rollback", body="Rollback", kind="rent"))
        await db.flush()
        await db.rollback()
        assert len(list(await db.scalars(select(PushJob)))) == 2
        calls = []
        monkeypatch.setattr(push, "send_push", lambda row, job: calls.append(job.id) or 503)
        assert await push.deliver_one(db)
        await db.commit()
        retry = await db.get(PushJob, calls[0])
        assert retry.status == "pending" and retry.attempts == 1
        assert push.aware(retry.next_attempt_at) > push.now()
        monkeypatch.setattr(push, "send_push", lambda row, job: 410)
        assert await push.deliver_one(db)
        await db.commit()
        assert len(list(await db.scalars(select(PushSubscription)))) == 1
        assert len(list(await db.scalars(select(PushJob)))) == 1
    await engine.dispose()


def test_send_push_encryption_and_vapid_are_accepted(monkeypatch):
    from app.core.config import get_settings
    from unittest.mock import Mock
    cfg = get_settings()
    key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(cfg, "push_vapid_private_key", encode(key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())))
    import requests
    fake = Mock()
    fake.status_code = 201
    # Exercise genuine pywebpush encryption/signing without sending anything.
    def request(session, method, url, **kwargs):
        assert url.startswith("https://fcm.googleapis.com/")
        assert kwargs["allow_redirects"] is False
        assert "Authorization" in kwargs["headers"].keys() or "authorization" in kwargs["headers"].keys()
        assert kwargs["headers"].get("Urgency") == ("high" if job.category == "messages" else None)
        return fake
    monkeypatch.setattr(requests.Session, "request", request)
    row = SimpleNamespace(endpoint="https://fcm.googleapis.com/fcm/send/example", id="device", **keys())
    job = SimpleNamespace(title="Fanecto", body="Update", path="/payments", tag="test", category="activity")
    assert push.send_push(row, job) == 201
    job.category = "messages"
    assert push.send_push(row, job) == 201


def test_chat_preview_media_and_bounded_text():
    import json
    assert push.chat_message_preview(SimpleNamespace(kind="text", body="hello\nthere")) == "hello there"
    assert len(push.chat_message_preview(SimpleNamespace(kind="text", body="😀" * 300))) == 200
    for media, label in [("audio/webm", "Sent a voice note"), ("image/png", "Sent a photo"), ("application/pdf", "Sent an attachment")]:
        message = SimpleNamespace(kind="attachment", body=json.dumps({"body": "", "attachments": [{"mime_type": media, "name": "private-file"}]}))
        assert push.chat_message_preview(message) == label
    assert push.chat_message_preview(SimpleNamespace(kind="attachment", body="malformed")) == "Sent an attachment"


@pytest.mark.asyncio
async def test_worker_delivers_even_when_reminder_maintenance_fails(monkeypatch):
    import asyncio
    from app.database import session
    from app.services import rent_service

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    delivered = asyncio.Event()

    async def fail_maintenance(db):
        raise ValueError("invalid legacy rental date")

    async def deliver(db):
        delivered.set()
        return False

    monkeypatch.setattr(push, "_schema_ready", False)
    monkeypatch.setattr(push, "configured", lambda: True)
    monkeypatch.setattr(session, "get_session_factory", lambda: factory)
    monkeypatch.setattr(rent_service, "reminders", fail_maintenance)
    monkeypatch.setattr(push, "deliver_one", deliver)
    task = asyncio.create_task(push.push_loop())
    try:
        await asyncio.wait_for(delivered.wait(), timeout=2)
        assert push.ready()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await engine.dispose()
