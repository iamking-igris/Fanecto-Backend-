"""Inspection reschedule suggestions and landlord/agent ↔ inspector chat."""

from datetime import datetime, timedelta, timezone

from test_inspection_api import _auth, _full_chain, _register
from test_inspection_cancel import _pay_and_await_access, _refunds_for
from test_realtime_and_badges import _connect, _receive, _recv_until


def _future(days: int = 5, hour: int = 14) -> str:
    stamp = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(days=days)
    return stamp.replace(hour=hour).isoformat()


def _assign_agent(client, ctx) -> tuple[str, dict]:
    agent_token, agent = _register(client, "agent")
    created = client.post(
        "/api/v1/agreements",
        json={
            "property_id": ctx["property_id"],
            "agent_id": agent["id"],
            "commission": 10,
            "responsibilities": "Manage inspections and enquiries",
        },
        headers=_auth(ctx["landlord_token"]),
    )
    assert created.status_code == 201, created.text
    accepted = client.post(
        f"/api/v1/agreements/{created.json()['id']}/decision",
        json={"action": "accept", "version": 1},
        headers=_auth(agent_token),
    )
    assert accepted.status_code == 200, accepted.text
    return agent_token, agent


def _detail(client, token: str, inspection_id: str) -> dict:
    resp = client.get(f"/api/v1/inspections/{inspection_id}", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _titles(client, token: str) -> list[str]:
    resp = client.get("/api/v1/notifications", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    return [row["title"] for row in resp.json()]


def test_landlord_suggests_another_time_notifies_and_keeps_full_refund(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    inspection_id = ctx["inspection_id"]
    suggested = _future()

    with _connect(client, ctx["seeker_token"]) as seeker_ws, _connect(
        client, ctx["inspector_token"]
    ) as inspector_ws:
        assert _receive(seeker_ws)["type"] == "connected"
        assert _receive(inspector_ws)["type"] == "connected"

        resp = client.post(
            f"/api/v1/inspections/{inspection_id}/suggest-time",
            json={"suggested_scheduled_at": suggested, "note": "Keys available later"},
            headers=_auth(ctx["landlord_token"]),
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "awaiting_property_authorization"
        assert body["property_authorization_status"] == "reschedule_suggested"
        assert body["reschedule_status"] == "pending"
        assert body["suggested_by_role"] == "landlord"
        assert body["suggested_note"] == "Keys available later"
        assert body["suggested_scheduled_at"]
        assert body["suggested_date"]
        assert body["suggested_time"]
        assert body["can_suggest_time"] is True
        assert body["can_accept_suggested_time"] is False
        assert body["full_refund_if_cancelled"] is True
        assert body["can_cancel"] is True

        seeker_event, seeker_seen = _recv_until(seeker_ws, "badges.updated")
        inspector_event, inspector_seen = _recv_until(inspector_ws, "badges.updated")
        assert "inspection.updated" in {item["type"] for item in seeker_seen}
        assert "notification.created" in {item["type"] for item in seeker_seen}
        assert "inspection.updated" in {item["type"] for item in inspector_seen}
        assert "notification.created" in {item["type"] for item in inspector_seen}
        assert seeker_event["payload"]["unread_notifications"] >= 1
        assert inspector_event["payload"]["unread_notifications"] >= 1

    seeker_view = _detail(client, ctx["seeker_token"], inspection_id)
    inspector_view = _detail(client, ctx["inspector_token"], inspection_id)
    landlord_view = _detail(client, ctx["landlord_token"], inspection_id)
    assert seeker_view["can_accept_suggested_time"] is True
    assert inspector_view["can_accept_suggested_time"] is True
    assert landlord_view["can_accept_suggested_time"] is False
    assert landlord_view["can_suggest_time"] is True
    assert "Inspection time suggested" in _titles(client, ctx["seeker_token"])
    assert "Inspection time suggested" in _titles(client, ctx["inspector_token"])

    cancelled = client.post(
        f"/api/v1/inspections/{inspection_id}/cancel",
        json={"reason": "Need a full refund before access is approved"},
        headers=_auth(ctx["seeker_token"]),
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["refund_amount"] == 25_000
    assert len(_refunds_for(inspection_id)) == 1


def test_legacy_access_suggest_time_still_stores_and_can_be_accepted(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    suggested = _future(days=6, hour=11)
    resp = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/access",
        json={
            "decision": "suggest_time",
            "suggested_scheduled_at": suggested,
            "note": "Please come after noon",
        },
        headers=_auth(ctx["landlord_token"]),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["property_authorization_status"] == "reschedule_suggested"
    assert body["reschedule_status"] == "pending"
    assert body["suggested_note"] == "Please come after noon"
    accepted = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/accept-suggested-time",
        headers=_auth(ctx["inspector_token"]),
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "confirmed"
    assert accepted.json()["property_authorization_status"] == "approved"


def test_managing_agent_suggests_another_time(client):
    ctx = _full_chain(client)
    agent_token, _agent = _assign_agent(client, ctx)
    _pay_and_await_access(client, ctx)
    suggested = _future(days=4, hour=9)

    resp = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/suggest-time",
        json={
            "suggested_date": suggested[:10],
            "suggested_time": "09:00",
            "reason": "Agent can host in the morning",
        },
        headers=_auth(agent_token),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["suggested_by_role"] == "agent"
    assert body["reschedule_status"] == "pending"
    assert body["suggested_note"] == "Agent can host in the morning"
    assert body["property_authorization_status"] == "reschedule_suggested"
    assert "Inspection time suggested" in _titles(client, ctx["seeker_token"])
    assert "Inspection time suggested" in _titles(client, ctx["inspector_token"])
    agent_view = _detail(client, agent_token, ctx["inspection_id"])
    assert agent_view["can_accept_suggested_time"] is False
    seeker_view = _detail(client, ctx["seeker_token"], ctx["inspection_id"])
    assert seeker_view["can_accept_suggested_time"] is True


def test_student_accepts_landlord_suggestion_and_inspection_confirms(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    suggested = _future(days=7, hour=16)
    suggested_resp = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/suggest-time",
        json={"suggested_scheduled_at": suggested, "note": "Saturday afternoon"},
        headers=_auth(ctx["landlord_token"]),
    )
    assert suggested_resp.status_code == 200, suggested_resp.text

    accepted = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/accept-suggested-time",
        headers=_auth(ctx["seeker_token"]),
    )
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["status"] == "confirmed"
    assert body["property_authorization_status"] == "approved"
    assert body["reschedule_status"] == "accepted"
    assert body["scheduled_at"]
    assert body["can_accept_suggested_time"] is False
    assert body["full_refund_if_cancelled"] is False
    assert "Suggested inspection time accepted" in _titles(client, ctx["landlord_token"])
    assert "Suggested inspection time accepted" in _titles(client, ctx["inspector_token"])

    started = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/start",
        headers=_auth(ctx["inspector_token"]),
    )
    assert started.status_code == 200, started.text
    assert started.json()["status"] == "in_progress"


def test_inspector_counter_then_landlord_accepts(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    first = _future(days=5, hour=10)
    counter = _future(days=8, hour=13)
    assert client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/suggest-time",
        json={"suggested_scheduled_at": first},
        headers=_auth(ctx["landlord_token"]),
    ).status_code == 200

    countered = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/suggest-time",
        json={"suggested_scheduled_at": counter, "note": "Morning is booked"},
        headers=_auth(ctx["inspector_token"]),
    )
    assert countered.status_code == 200, countered.text
    body = countered.json()
    assert body["suggested_by_role"] == "inspector"
    assert body["reschedule_status"] == "pending"
    assert body["status"] == "awaiting_property_authorization"
    landlord_view = _detail(client, ctx["landlord_token"], ctx["inspection_id"])
    seeker_view = _detail(client, ctx["seeker_token"], ctx["inspection_id"])
    inspector_view = _detail(client, ctx["inspector_token"], ctx["inspection_id"])
    assert landlord_view["can_accept_suggested_time"] is True
    assert seeker_view["can_accept_suggested_time"] is True
    assert inspector_view["can_accept_suggested_time"] is False

    accepted = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/accept-suggested-time",
        headers=_auth(ctx["landlord_token"]),
    )
    assert accepted.status_code == 200, accepted.text
    confirmed = accepted.json()
    assert confirmed["status"] == "confirmed"
    assert confirmed["property_authorization_status"] == "approved"
    assert confirmed["reschedule_status"] == "accepted"


def test_reschedule_after_confirmation_updates_scheduled_time(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    approved = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/access",
        json={"decision": "approve"},
        headers=_auth(ctx["landlord_token"]),
    )
    assert approved.status_code == 200, approved.text
    original = approved.json()["scheduled_at"]
    suggested = _future(days=9, hour=15)
    proposed = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/suggest-time",
        json={"suggested_scheduled_at": suggested, "note": "Need a later slot"},
        headers=_auth(ctx["inspector_token"]),
    )
    assert proposed.status_code == 200, proposed.text
    assert proposed.json()["status"] == "confirmed"
    assert proposed.json()["property_authorization_status"] == "approved"
    accepted = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/accept-suggested-time",
        headers=_auth(ctx["seeker_token"]),
    )
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["status"] == "confirmed"
    assert body["property_authorization_status"] == "approved"
    assert body["reschedule_status"] == "accepted"
    assert body["scheduled_at"] != original


def test_unrelated_user_cannot_suggest_accept_or_chat(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    other_token, _ = _register(client, "landlord")
    inspection_id = ctx["inspection_id"]
    suggested = _future()

    assert client.post(
        f"/api/v1/inspections/{inspection_id}/suggest-time",
        json={"suggested_scheduled_at": suggested},
        headers=_auth(other_token),
    ).status_code == 403
    assert client.post(
        f"/api/v1/inspections/{inspection_id}/access",
        json={"decision": "suggest_time", "suggested_scheduled_at": suggested},
        headers=_auth(ctx["landlord_token"]),
    ).status_code == 200
    assert client.post(
        f"/api/v1/inspections/{inspection_id}/accept-suggested-time",
        headers=_auth(other_token),
    ).status_code == 403
    assert client.post(
        f"/api/v1/inspections/{inspection_id}/chat-inspector",
        json={"message": "Hello"},
        headers=_auth(other_token),
    ).status_code == 403
    detail = _detail(client, ctx["seeker_token"], inspection_id)
    assert detail["status"] == "awaiting_property_authorization"
    assert detail["reschedule_status"] == "pending"


def test_landlord_and_agent_chat_inspector_idempotently_with_live_events(client):
    ctx = _full_chain(client)
    agent_token, agent = _assign_agent(client, ctx)
    _pay_and_await_access(client, ctx)
    inspection_id = ctx["inspection_id"]

    landlord_detail = _detail(client, ctx["landlord_token"], inspection_id)
    assert landlord_detail["can_chat_inspector"] is True
    inspector_detail = _detail(client, ctx["inspector_token"], inspection_id)
    assert inspector_detail["can_chat_inspector"] is True

    with _connect(client, ctx["inspector_token"]) as inspector_ws:
        assert _receive(inspector_ws)["type"] == "connected"
        opened = client.post(
            f"/api/v1/inspections/{inspection_id}/chat-inspector",
            json={"message": "Can we confirm access for Saturday?"},
            headers=_auth(ctx["landlord_token"]),
        )
        assert opened.status_code == 200, opened.text
        conversation = opened.json()
        assert conversation["context"] == "inspection"
        assert conversation["inspection_id"] == inspection_id
        assert conversation["property_id"] == ctx["property_id"]
        assert set(conversation["participant_ids"]) == {
            ctx["landlord"]["id"],
            ctx["inspector"]["id"],
        }
        created, seen = _recv_until(inspector_ws, "message.created")
        assert created["payload"]["conversation_id"] == conversation["id"]
        badges, more = _recv_until(inspector_ws, "badges.updated")
        seen.extend(more)
        types = {item["type"] for item in seen}
        assert "conversation.updated" in types
        assert badges["payload"]["unread_messages"] >= 1

    again = client.post(
        f"/api/v1/inspections/{inspection_id}/chat-inspector",
        headers=_auth(ctx["landlord_token"]),
    )
    assert again.status_code == 200, again.text
    assert again.json()["id"] == conversation["id"]

    landlord_after = _detail(client, ctx["landlord_token"], inspection_id)
    assert landlord_after["inspector_conversation_id"] == conversation["id"]

    inspector_inbox = client.get(
        "/api/v1/messages/conversations", headers=_auth(ctx["inspector_token"])
    )
    assert inspector_inbox.status_code == 200, inspector_inbox.text
    assert conversation["id"] in {row["id"] for row in inspector_inbox.json()}
    landlord_inbox = client.get(
        "/api/v1/messages/conversations", headers=_auth(ctx["landlord_token"])
    )
    assert conversation["id"] in {row["id"] for row in landlord_inbox.json()}

    history = client.get(
        f"/api/v1/messages/conversations/{conversation['id']}",
        headers=_auth(ctx["inspector_token"]),
    )
    assert history.status_code == 200, history.text
    assert any(row["body"] == "Can we confirm access for Saturday?" for row in history.json())

    reply = client.post(
        f"/api/v1/messages/conversations/{conversation['id']}",
        json={"body": "Yes, I will be there."},
        headers=_auth(ctx["inspector_token"]),
    )
    assert reply.status_code == 200, reply.text
    landlord_history = client.get(
        f"/api/v1/messages/conversations/{conversation['id']}",
        headers=_auth(ctx["landlord_token"]),
    )
    assert any(row["body"] == "Yes, I will be there." for row in landlord_history.json())

    agent_chat = client.post(
        f"/api/v1/inspections/{inspection_id}/chat-inspector",
        json={"message": "Agent here, please use the side gate."},
        headers=_auth(agent_token),
    )
    assert agent_chat.status_code == 200, agent_chat.text
    assert agent_chat.json()["id"] != conversation["id"]
    assert set(agent_chat.json()["participant_ids"]) == {agent["id"], ctx["inspector"]["id"]}
    reused_agent = client.post(
        f"/api/v1/inspections/{inspection_id}/chat-inspector",
        headers=_auth(agent_token),
    )
    assert reused_agent.json()["id"] == agent_chat.json()["id"]
    agent_inbox = client.get("/api/v1/messages/conversations", headers=_auth(agent_token))
    assert agent_chat.json()["id"] in {row["id"] for row in agent_inbox.json()}

    seeker_chat = _detail(client, ctx["seeker_token"], inspection_id)
    assert seeker_chat["conversation_id"]
    assert seeker_chat["conversation_id"] != conversation["id"]
    student_history = client.get(
        f"/api/v1/messages/conversations/{seeker_chat['conversation_id']}",
        headers=_auth(ctx["seeker_token"]),
    )
    assert student_history.status_code == 200, student_history.text
    outsider = client.get(
        f"/api/v1/messages/conversations/{conversation['id']}",
        headers=_auth(ctx["seeker_token"]),
    )
    assert outsider.status_code == 403
