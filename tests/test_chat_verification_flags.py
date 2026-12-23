"""Chat payloads carry Fanecto Verified and identity verification flags."""

import os
import sqlite3

from app.core.config import get_settings
from test_realtime_and_badges import ORIGIN, _recv_until, _receive
from test_rental_chat import _create, _headers, _publish, _register


def _db_exec(sql: str, params: tuple = ()) -> None:
    url = os.environ["DATABASE_URL"]
    path = url.split("///", 1)[1]
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _assert_flags(person: dict, *, fanecto_verified: bool, verification_status: str, role: str) -> None:
    assert person["fanecto_verified"] is fanecto_verified
    assert person["verification_status"] == verification_status
    assert person["role"] == role
    assert person["identity_verified"] is (verification_status == "verified")


def _assert_conversation_flags(chat: dict, peer_id: str, *, fanecto_verified: bool, verification_status: str, role: str) -> None:
    peer = next(person for person in chat["participants"] if person["id"] == peer_id)
    _assert_flags(peer, fanecto_verified=fanecto_verified, verification_status=verification_status, role=role)
    _assert_flags(
        chat["participant_profiles"][peer_id],
        fanecto_verified=fanecto_verified,
        verification_status=verification_status,
        role=role,
    )
    assert chat["counterpart"]["id"] == peer_id
    assert chat["other_user"]["id"] == peer_id
    _assert_flags(
        chat["counterpart"],
        fanecto_verified=fanecto_verified,
        verification_status=verification_status,
        role=role,
    )
    if chat.get("last_message"):
        sender = chat["last_message"]["sender"]
        assert sender["id"] == chat["last_message"]["sender_id"]
        assert "fanecto_verified" in sender
        assert "verification_status" in sender
        assert "role" in sender


def test_conversation_and_message_payloads_include_verification_flags(client):
    landlord_token, landlord_id = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    prop = _create(client, landlord_token)
    _publish(client, landlord_token, prop["id"])

    opened = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": prop["id"], "body": "Is Saturday possible?"},
        headers=_headers(student_token),
    )
    assert opened.status_code == 200, opened.text
    detail = opened.json()
    conversation_id = detail["id"]
    _assert_conversation_flags(
        detail, landlord_id, fanecto_verified=False, verification_status="unverified", role="landlord"
    )
    _assert_flags(
        detail["last_message"]["sender"],
        fanecto_verified=False,
        verification_status="unverified",
        role="student",
    )

    inbox = client.get("/api/v1/messages/conversations", headers=_headers(landlord_token))
    assert inbox.status_code == 200, inbox.text
    listed = next(row for row in inbox.json() if row["id"] == conversation_id)
    _assert_conversation_flags(
        listed, student_id, fanecto_verified=False, verification_status="unverified", role="student"
    )

    history = client.get(
        f"/api/v1/messages/conversations/{conversation_id}",
        headers=_headers(landlord_token),
    )
    assert history.status_code == 200, history.text
    first = history.json()[0]
    assert first["sender_id"] == student_id
    _assert_flags(first["sender"], fanecto_verified=False, verification_status="unverified", role="student")
    _assert_flags(first["author"], fanecto_verified=False, verification_status="unverified", role="student")

    reply = client.post(
        f"/api/v1/messages/conversations/{conversation_id}",
        json={"body": "Yes, Saturday works."},
        headers=_headers(landlord_token),
    )
    assert reply.status_code == 200, reply.text
    sent = reply.json()
    _assert_flags(sent["sender"], fanecto_verified=False, verification_status="unverified", role="landlord")
    _assert_flags(sent["author"], fanecto_verified=False, verification_status="unverified", role="landlord")

    fetched = client.get(
        f"/api/v1/messages/conversations/{conversation_id}/messages/{sent['id']}",
        headers=_headers(student_token),
    )
    assert fetched.status_code == 200, fetched.text
    _assert_flags(
        fetched.json()["sender"],
        fanecto_verified=False,
        verification_status="unverified",
        role="landlord",
    )


def test_toggling_fanecto_verified_is_reflected_in_chat_payloads(client):
    landlord_token, landlord_id = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    prop = _create(client, landlord_token)
    _publish(client, landlord_token, prop["id"])
    conversation_id = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": prop["id"], "body": "Hello"},
        headers=_headers(student_token),
    ).json()["id"]

    _db_exec(
        "UPDATE users SET fanecto_verified=1, verification_status='pending' WHERE id=?",
        (landlord_id,),
    )

    listed = next(
        row
        for row in client.get("/api/v1/messages/conversations", headers=_headers(student_token)).json()
        if row["id"] == conversation_id
    )
    _assert_conversation_flags(
        listed, landlord_id, fanecto_verified=True, verification_status="pending", role="landlord"
    )
    assert listed["counterpart"]["identity_verified"] is False

    reply = client.post(
        f"/api/v1/messages/conversations/{conversation_id}",
        json={"body": "Verified reply"},
        headers=_headers(landlord_token),
    )
    assert reply.status_code == 200, reply.text
    _assert_flags(reply.json()["sender"], fanecto_verified=True, verification_status="pending", role="landlord")

    history = client.get(
        f"/api/v1/messages/conversations/{conversation_id}",
        headers=_headers(student_token),
    ).json()
    landlord_message = next(row for row in history if row["sender_id"] == landlord_id)
    _assert_flags(
        landlord_message["sender"],
        fanecto_verified=True,
        verification_status="pending",
        role="landlord",
    )

    _db_exec("UPDATE users SET fanecto_verified=0 WHERE id=?", (landlord_id,))
    listed_after = next(
        row
        for row in client.get("/api/v1/messages/conversations", headers=_headers(student_token)).json()
        if row["id"] == conversation_id
    )
    assert listed_after["counterpart"]["fanecto_verified"] is False
    assert listed_after["participant_profiles"][landlord_id]["fanecto_verified"] is False
    assert listed_after["last_message"]["sender"]["fanecto_verified"] is False


def test_websocket_broadcasts_include_verification_flags(client):
    landlord_token, landlord_id = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    prop = _create(client, landlord_token)
    _publish(client, landlord_token, prop["id"])
    _db_exec(
        "UPDATE users SET fanecto_verified=1, verification_status='verified' WHERE id=?",
        (student_id,),
    )

    with client.websocket_connect(f"/api/v1/ws?token={landlord_token}", headers=ORIGIN) as ws:
        assert _receive(ws)["type"] == "connected"
        opened = client.post(
            "/api/v1/messages/conversations",
            json={"property_id": prop["id"], "body": "Live hello"},
            headers=_headers(student_token),
        )
        assert opened.status_code == 200, opened.text
        created, seen = _recv_until(ws, "message.created")
        payload = created["payload"]
        _assert_flags(payload["sender"], fanecto_verified=True, verification_status="verified", role="student")
        student_card = next(person for person in payload["participants"] if person["id"] == student_id)
        landlord_card = next(person for person in payload["participants"] if person["id"] == landlord_id)
        _assert_flags(student_card, fanecto_verified=True, verification_status="verified", role="student")
        _assert_flags(landlord_card, fanecto_verified=False, verification_status="unverified", role="landlord")
        updated, more = _recv_until(ws, "conversation.updated")
        seen.extend(more)
        live = updated["payload"]
        assert live["id"] == opened.json()["id"]
        _assert_flags(
            live["last_message"]["sender"],
            fanecto_verified=True,
            verification_status="verified",
            role="student",
        )
        assert {person["id"] for person in live["participants"]} == {student_id, landlord_id}


def test_presence_peers_include_verification_flags(client):
    landlord_token, landlord_id = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    prop = _create(client, landlord_token)
    _publish(client, landlord_token, prop["id"])
    client.post(
        "/api/v1/messages/conversations",
        json={"property_id": prop["id"]},
        headers=_headers(student_token),
    )
    _db_exec(
        "UPDATE users SET fanecto_verified=1, verification_status='verified' WHERE id=?",
        (landlord_id,),
    )
    path = "/api/v1/messages/presence/ws"
    with client.websocket_connect(path, headers={"origin": get_settings().frontend_url}) as ws:
        ws.send_json({"type": "auth", "token": student_token})
        snapshot = ws.receive_json()
        peer = snapshot["peers"][landlord_id]
        _assert_flags(peer, fanecto_verified=True, verification_status="verified", role="landlord")
        assert peer["id"] == landlord_id


def test_agreement_chat_list_includes_verification_flags(client):
    landlord_token, landlord_id = _register(client, "landlord")
    agent_token, agent_id = _register(client, "agent")
    opened = client.post(f"/api/v1/agreements/chat/{agent_id}", headers=_headers(landlord_token))
    assert opened.status_code == 200, opened.text
    conversation_id = opened.json()["id"]
    listed = next(
        row
        for row in client.get("/api/v1/messages/conversations", headers=_headers(landlord_token)).json()
        if row["id"] == conversation_id
    )
    _assert_conversation_flags(
        listed, agent_id, fanecto_verified=False, verification_status="unverified", role="agent"
    )
    reply = client.post(
        f"/api/v1/messages/conversations/{conversation_id}",
        json={"body": "Can we discuss management?"},
        headers=_headers(agent_token),
    )
    assert reply.status_code == 200, reply.text
    _assert_flags(reply.json()["sender"], fanecto_verified=False, verification_status="unverified", role="agent")
