from datetime import datetime, timezone

import pytest
from starlette.websockets import WebSocketDisconnect

from app.core.config import get_settings
from app.database.session import get_session_factory
from app.models.messaging import ChatPresence, Conversation
from app.services import chat_presence as presence
from test_rental_chat import _register, _create, _publish, _headers

PATH = "/api/v1/messages/presence"
def connect(client):
    return client.websocket_connect(PATH + "/ws", headers={"origin": get_settings().frontend_url})


def login(ws, token):
    ws.send_json({"type": "auth", "token": token})
    return ws.receive_json()


def test_presence_socket_scope_privacy_and_multiple_tabs(client):
    landlord, landlord_id = _register(client, "landlord")
    student, student_id = _register(client, "student")
    outsider, outsider_id = _register(client, "inspector")
    prop = _create(client, landlord)
    _publish(client, landlord, prop["id"])
    conv = client.post("/api/v1/messages/conversations", headers=_headers(student),
                       json={"property_id": prop["id"]}).json()["id"]
    assert client.get(PATH + "/settings", headers=_headers(student)).json() == {"visible": True}
    with connect(client) as owner:
        assert login(owner, landlord)["peers"][student_id]["online"] is False
        with connect(client) as seeker:
            assert login(seeker, student)["peers"][landlord_id]["online"] is True
            assert owner.receive_json()["peers"][student_id]["online"] is True
            with connect(client) as stranger:
                assert login(stranger, outsider)["peers"] == {}
                assert outsider_id not in presence.snapshot({})["peers"]
            with connect(client) as other_tab:
                assert login(other_tab, student)["peers"][landlord_id]["online"] is True
            assert any(c.user_id == student_id for c in presence.connections.values())
            seeker.send_json({"type": "activity", "activity": "typing", "conversation_id": conv})
            assert owner.receive_json()["activities"][conv][student_id] == "typing"
            seeker.send_json({"type": "activity", "activity": None})
            assert owner.receive_json()["activities"] == {}
            assert client.put(PATH + "/settings", headers=_headers(student), json={"visible": False}).json() == {"visible": False}
            assert student_id not in owner.receive_json()["peers"]
            assert seeker.receive_json()["peers"] == {}
        assert client.get(PATH + "/settings", headers=_headers(student)).json() == {"visible": False}
    assert not presence.connections


def test_presence_socket_rejects_bad_token_and_origin(client):
    with connect(client) as ws:
        ws.send_json({"type": "auth", "token": "not-a-token"})
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(PATH + "/ws", headers={"origin": "https://evil.example"}):
            pass


def test_snapshot_activity_scope_timeout_and_recording_priority():
    now = 100
    scope = {
        ("a", "peer"): (True, datetime(2026, 1, 1, tzinfo=timezone.utc)),
        ("b", "peer"): (True, datetime(2026, 1, 1, tzinfo=timezone.utc)),
        ("a", "hidden"): (False, None),
        ("a", "stale"): (True, None),
    }
    presence.connections.update({
        "one": presence.PresenceConnection("peer", now, "a", "typing", now),
        "two": presence.PresenceConnection("peer", now, "a", "recording", now),
        "hidden": presence.PresenceConnection("hidden", now, "a", "typing", now),
        "stale": presence.PresenceConnection("stale", now - 46, "a", "typing", now),
        "outsider": presence.PresenceConnection("outsider", now, "a", "typing", now),
    })
    try:
        state = presence.snapshot(scope, now=now)
        assert state["peers"]["peer"]["online"]
        assert state["activities"] == {"a": {"peer": "recording"}}
        assert not state["peers"]["stale"]["online"]
        assert "hidden" not in state["peers"] and "outsider" not in state["peers"]
        assert presence.snapshot(scope, now=now + 8)["activities"] == {}
        assert presence.snapshot(scope, own_visible=False, now=now) == {"peers": {}, "activities": {}}
        assert presence.snapshot(scope, now=now + 46)["peers"]["peer"]["last_seen"].startswith("2026-01-01")
    finally:
        presence.connections.clear()


def test_last_seen_and_locked_chat_scope(client):
    landlord, landlord_id = _register(client, "landlord")
    student, student_id = _register(client, "student")
    prop = _create(client, landlord)
    _publish(client, landlord, prop["id"])
    cid = client.post("/api/v1/messages/conversations", headers=_headers(student),
                      json={"property_id": prop["id"]}).json()["id"]

    async def lock():
        async with get_session_factory()() as db:
            row = await db.get(Conversation, cid)
            row.restricted = True
            await db.commit()

    client.portal.call(lock)
    with connect(client) as owner:
        assert login(owner, landlord)["peers"] == {}
        with connect(client) as seeker:
            assert login(seeker, student)["peers"] == {}
    async def checkpoint():
        async with get_session_factory()() as db:
            row = await db.get(ChatPresence, student_id)
            return row.last_seen_at
    assert client.portal.call(checkpoint) is not None
