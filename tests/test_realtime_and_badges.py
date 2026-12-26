"""Live WebSocket updates and navbar badge counts."""

import queue
import threading

import pytest
from starlette.websockets import WebSocketDisconnect

from app.core.config import get_settings
from test_inspection_api import _auth, _published_property, _register
from test_rental_chat import _create, _publish, _register as _register_ids


ORIGIN = {"origin": get_settings().frontend_url}


def _connect(client, token: str | None, path: str = "/api/v1/ws"):
    query = f"?token={token}" if token is not None else ""
    return client.websocket_connect(path + query, headers=ORIGIN)


def _receive(ws, timeout: float = 3):
    result = queue.Queue()

    def reader():
        try:
            result.put(ws.receive_json())
        except Exception as exc:  # noqa: BLE001
            result.put(exc)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise AssertionError("Timed out waiting for a live event")
    value = result.get()
    if isinstance(value, Exception):
        raise value
    return value


def _recv_until(ws, event_type: str, limit: int = 25):
    seen = []
    for _ in range(limit):
        message = _receive(ws)
        seen.append(message)
        if message.get("type") == event_type:
            return message, seen
    raise AssertionError(f"Did not receive {event_type}: {seen}")


def test_websocket_auth_ping_and_root_alias(client):
    token, user = _register(client, "student")
    with pytest.raises(WebSocketDisconnect) as rejected:
        with _connect(client, "not-a-token"):
            pass
    assert rejected.value.code == 4401

    with _connect(client, token) as ws:
        hello = _receive(ws)
        assert hello["type"] == "connected"
        assert hello["payload"]["user_id"] == user["id"]
        ws.send_text("ping")
        assert _receive(ws) == {"type": "pong"}
        ws.send_json({"type": "ping"})
        assert _receive(ws) == {"type": "pong"}

    with _connect(client, token, path="/ws") as ws:
        assert _receive(ws)["payload"]["user_id"] == user["id"]


def test_live_events_for_message_inspection_notification_and_agreement(client):
    landlord_token, landlord = _register(client, "landlord")
    agent_token, agent = _register(client, "agent")
    student_token, student = _register(client, "student")
    inspector_token, inspector = _register(client, "inspector")
    prop_id = _published_property(client, landlord_token)

    with _connect(client, landlord_token) as landlord_ws, _connect(client, inspector_token) as inspector_ws, _connect(
        client, student_token
    ) as student_ws, _connect(client, agent_token) as agent_ws:
        for ws in (landlord_ws, inspector_ws, student_ws, agent_ws):
            assert _receive(ws)["type"] == "connected"

        conversation = client.post(
            "/api/v1/messages/conversations",
            headers=_auth(student_token),
            json={"property_id": prop_id, "body": "Is Saturday possible?"},
        )
        assert conversation.status_code == 200, conversation.text
        created, seen = _recv_until(landlord_ws, "message.created")
        assert created["payload"]["conversation_id"] == conversation.json()["id"]
        badges, more = _recv_until(landlord_ws, "badges.updated")
        seen.extend(more)
        assert badges["payload"]["unread_messages"] >= 1

        requested = client.post(
            "/api/v1/inspections/requests",
            headers=_auth(student_token),
            json={"property_id": prop_id, "inspector_id": inspector["id"]},
        )
        assert requested.status_code == 200, requested.text
        inspection_event, inspector_seen = _recv_until(inspector_ws, "badges.updated")
        types = {item["type"] for item in inspector_seen}
        assert "inspection.updated" in types
        assert "notification.created" in types
        inspection_payload = next(item["payload"] for item in inspector_seen if item["type"] == "inspection.updated")
        assert inspection_payload["id"] == requested.json()["id"]
        notice = next(item for item in inspector_seen if item["type"] == "notification.created")
        assert notice["payload"]["kind"] == "inspection"
        inspector_badges = inspection_event
        assert inspector_badges["payload"]["pending_inspections"] >= 1
        assert inspector_badges["payload"]["unread_notifications"] >= 1

        unread = client.get("/api/v1/notifications", headers=_auth(inspector_token)).json()
        target = next(row for row in unread if row["title"] == "New inspection request")
        marked = client.post(
            f"/api/v1/notifications/{target['id']}/read",
            headers=_auth(inspector_token),
        )
        assert marked.status_code == 200
        updated, _ = _recv_until(inspector_ws, "notification.updated")
        assert updated["payload"]["id"] == target["id"]
        assert updated["payload"]["read"] is True

        chat = client.post(f"/api/v1/agreements/chat/{agent['id']}", headers=_auth(landlord_token))
        assert chat.status_code == 200, chat.text
        proposed = client.post(
            "/api/v1/agreements",
            headers=_auth(landlord_token),
            json={
                "property_id": prop_id,
                "agent_id": agent["id"],
                "commission": 10,
                "responsibilities": "Manage enquiries",
            },
        )
        assert proposed.status_code == 201, proposed.text
        agreement_event, agent_seen = _recv_until(agent_ws, "badges.updated")
        agreement_payload = next(
            item["payload"] for item in agent_seen if item["type"] == "agreement.updated"
        )
        assert agreement_payload["id"] == proposed.json()["id"]
        agent_badges = agreement_event
        assert agent_badges["payload"]["pending_agreements"] >= 1


def test_badge_summary_for_each_role(client):
    landlord_token, landlord_id = _register_ids(client, "landlord")
    agent_token, agent_id = _register_ids(client, "agent")
    inspector_token, inspector_id = _register_ids(client, "inspector")
    student_token, student_id = _register_ids(client, "student")
    landlord_headers = {"Authorization": f"Bearer {landlord_token}"}
    agent_headers = {"Authorization": f"Bearer {agent_token}"}
    inspector_headers = {"Authorization": f"Bearer {inspector_token}"}
    student_headers = {"Authorization": f"Bearer {student_token}"}

    empty = client.get("/api/v1/notifications/summary", headers=student_headers)
    assert empty.status_code == 200, empty.text
    assert empty.json() == {
        "unread_messages": 0,
        "unread_notifications": 0,
        "pending_agreements": 0,
        "pending_inspections": 0,
    }
    alias = client.get("/api/v1/badges", headers=student_headers)
    assert alias.status_code == 200
    assert alias.json() == empty.json()

    prop = _create(client, landlord_token)
    _publish(client, landlord_token, prop["id"])
    opened = client.post(
        "/api/v1/messages/conversations",
        headers=student_headers,
        json={"property_id": prop["id"], "body": "Hello"},
    )
    assert opened.status_code == 200, opened.text
    landlord_badges = client.get("/api/v1/badges", headers=landlord_headers).json()
    assert landlord_badges["unread_messages"] >= 1

    requested = client.post(
        "/api/v1/inspections/requests",
        headers=student_headers,
        json={"property_id": prop["id"], "inspector_id": inspector_id},
    )
    assert requested.status_code == 200, requested.text
    inspection_id = requested.json()["id"]
    assert client.get("/api/v1/badges", headers=inspector_headers).json()["pending_inspections"] >= 1
    assert client.get("/api/v1/badges", headers=student_headers).json()["pending_inspections"] == 0
    assert client.get("/api/v1/badges", headers=inspector_headers).json()["unread_notifications"] >= 1

    scheduled = "2030-01-15T10:00:00+00:00"
    quote = client.post(
        "/api/v1/inspections/quotes",
        headers=inspector_headers,
        json={"inspection_id": inspection_id, "scheduled_at": scheduled, "inspection_fee": 20000},
    )
    assert quote.status_code == 200, quote.text
    assert client.get("/api/v1/badges", headers=student_headers).json()["pending_inspections"] == 1
    assert client.get("/api/v1/badges", headers=inspector_headers).json()["pending_inspections"] == 0
    assert client.post(
        f"/api/v1/inspections/quotes/{quote.json()['id']}/respond",
        headers=student_headers,
        json={"action": "accept"},
    ).status_code == 200
    paid = client.post(
        f"/api/v1/inspections/quotes/{quote.json()['id']}/pay",
        headers=student_headers,
    )
    assert paid.status_code == 200, paid.text
    landlord_after_pay = client.get("/api/v1/badges", headers=landlord_headers).json()
    assert landlord_after_pay["pending_inspections"] >= 1
    assert client.get("/api/v1/badges", headers=student_headers).json()["pending_inspections"] == 0
    assert client.get("/api/v1/badges", headers=inspector_headers).json()["pending_inspections"] == 0
    assert landlord_after_pay["unread_notifications"] >= 1

    proposed = client.post(
        "/api/v1/agreements",
        headers=landlord_headers,
        json={
            "property_id": prop["id"],
            "agent_id": agent_id,
            "commission": 10,
            "responsibilities": "Manage enquiries",
        },
    )
    assert proposed.status_code == 201, proposed.text
    assert client.get("/api/v1/badges", headers=agent_headers).json()["pending_agreements"] == 1
    assert client.get("/api/v1/badges", headers=landlord_headers).json()["pending_agreements"] == 0
    countered = client.post(
        f"/api/v1/agreements/{proposed.json()['id']}/decision",
        headers=agent_headers,
        json={
            "action": "counter",
            "version": 1,
            "terms": {"commission": 12, "responsibilities": "Manage enquiries and viewings"},
        },
    )
    assert countered.status_code == 200, countered.text
    assert client.get("/api/v1/badges", headers=landlord_headers).json()["pending_agreements"] == 1
    assert client.get("/api/v1/badges", headers=agent_headers).json()["pending_agreements"] == 0
    assert student_id and landlord_id

def test_admin_badge_clears_for_all_admins_on_dispute_resolution(client):
    from test_admin_search_settings_disputes import _admin

    admin_token, _ = _admin(client)
    other_admin_token, _ = _admin(client)
    student_token, _ = _register(client, "student")
    landlord_token, landlord = _register(client, "landlord")
    inspector_token, inspector = _register(client, "inspector")
    property_id = _published_property(client, landlord_token)
    requested = client.post("/api/v1/inspections/requests", headers=_auth(student_token),
                            json={"property_id": property_id, "inspector_id": inspector["id"]})
    assert requested.status_code == 200, requested.text
    baseline = client.get("/api/v1/badges", headers=_auth(admin_token)).json()
    assert baseline["pending_inspections"] == baseline["pending_agreements"] == 0

    with _connect(client, admin_token) as first, _connect(client, other_admin_token) as second:
        for ws in (first, second):
            assert _receive(ws)["type"] == "connected"
        created = client.post("/api/v1/disputes", headers=_auth(student_token), json={
            "type": "report", "category": "property", "subject": "Listing issue",
            "description": "The listing needs review.", "against_user_id": landlord["id"],
            "property_id": property_id,
        })
        assert created.status_code == 200, created.text
        for ws in (first, second):
            event, _ = _recv_until(ws, "badges.updated")
            assert event["payload"]["disputes_open"] == baseline["disputes_open"] + 1
        resolved = client.post(f"/api/v1/admin/disputes/{created.json()['id']}/status",
                               headers=_auth(admin_token), json={"status": "resolved"})
        assert resolved.status_code == 200, resolved.text
        for ws in (first, second):
            event, _ = _recv_until(ws, "badges.updated")
            assert event["payload"]["disputes_open"] == baseline["disputes_open"]
        assert client.get("/api/v1/badges", headers=_auth(admin_token)).json()["disputes_open"] == baseline["disputes_open"]
