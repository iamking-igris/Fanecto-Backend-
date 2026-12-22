"""End-to-end inspection chain: request → quote → accept → pay → access →
report, plus latest_quote serialization, report access control and the
server-side notification emission."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest


def _register(client, role: str) -> tuple[str, dict]:
    email = f"{role}-{uuid.uuid4().hex[:12]}@test.fanecto"
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "secret123",
            "first_name": "Test",
            "last_name": role.title(),
            "role": role,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return data["access_token"], data["user"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _published_property(client, landlord_token: str) -> str:
    resp = client.post(
        "/api/v1/properties",
        json={
            "title": "Cozy self-con at Yaba",
            "property_type": "self_contained",
            "state": "Lagos",
            "area": "Yaba",
            "rent_amount": 450_000,
        },
        headers=_auth(landlord_token),
    )
    assert resp.status_code == 200, resp.text
    prop_id = resp.json()["id"]
    resp = client.post(
        f"/api/v1/properties/{prop_id}/publish",
        headers=_auth(landlord_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "published"
    return prop_id


def _full_chain(client):
    """Runs the chain up to (but excluding) report submission.

    Returns a dict of ids/tokens for further assertions.
    """
    seeker_token, seeker = _register(client, "seeker")
    inspector_token, inspector = _register(client, "inspector")
    landlord_token, landlord = _register(client, "landlord")

    prop_id = _published_property(client, landlord_token)

    # seeker requests an inspection
    resp = client.post(
        "/api/v1/inspections/requests",
        json={"property_id": prop_id, "inspector_id": inspector["id"]},
        headers=_auth(seeker_token),
    )
    assert resp.status_code == 200, resp.text
    inspection = resp.json()
    inspection_id = inspection["id"]
    assert inspection["latest_quote"] is None

    # inspector quotes
    scheduled = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    resp = client.post(
        "/api/v1/inspections/quotes",
        json={
            "inspection_id": inspection_id,
            "scheduled_at": scheduled,
            "inspection_fee": 20_000,
            "transport_fee": 5_000,
        },
        headers=_auth(inspector_token),
    )
    assert resp.status_code == 200, resp.text
    quote = resp.json()
    assert quote["total_payable"] == 25_000
    assert quote["fanecto_share"] == 5_000 and quote["inspector_share"] == 20_000

    return {
        "seeker_token": seeker_token,
        "seeker": seeker,
        "inspector_token": inspector_token,
        "inspector": inspector,
        "landlord_token": landlord_token,
        "landlord": landlord,
        "property_id": prop_id,
        "inspection_id": inspection_id,
        "quote": quote,
        "scheduled": scheduled,
    }


def test_full_inspection_chain_with_report_access(client):
    ctx = _full_chain(client)
    seeker_token = ctx["seeker_token"]
    inspector_token = ctx["inspector_token"]
    landlord_token = ctx["landlord_token"]
    inspection_id = ctx["inspection_id"]
    quote_id = ctx["quote"]["id"]

    # latest_quote present in /inspections/mine for BOTH seeker and inspector
    resp = client.get("/api/v1/inspections/mine", headers=_auth(seeker_token))
    assert resp.status_code == 200
    seeker_mine = resp.json()
    assert len(seeker_mine) == 1
    assert seeker_mine[0]["id"] == inspection_id
    assert seeker_mine[0]["latest_quote"] is not None
    assert seeker_mine[0]["latest_quote"]["id"] == quote_id
    assert seeker_mine[0]["latest_quote"]["total_payable"] == 25_000
    assert seeker_mine[0]["latest_quote"]["fanecto_share"] == 5_000
    assert seeker_mine[0]["latest_quote"]["inspector_share"] == 20_000

    resp = client.get("/api/v1/inspections/mine", headers=_auth(inspector_token))
    assert resp.status_code == 200
    inspector_mine = resp.json()
    assert len(inspector_mine) == 1
    assert inspector_mine[0]["id"] == inspection_id
    assert inspector_mine[0]["latest_quote"] is not None
    assert inspector_mine[0]["latest_quote"]["id"] == quote_id

    # detail endpoint carries latest_quote + additive fields
    resp = client.get(f"/api/v1/inspections/{inspection_id}", headers=_auth(seeker_token))
    assert resp.status_code == 200
    detail = resp.json()
    assert detail["latest_quote"]["id"] == quote_id
    assert "refund_status" in detail
    assert "conversation_id" in detail

    # seeker accepts the quote
    resp = client.post(
        f"/api/v1/inspections/quotes/{quote_id}/respond",
        json={"action": "accept"},
        headers=_auth(seeker_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "accepted"

    # pay (mock provider)
    resp = client.post(
        f"/api/v1/inspections/quotes/{quote_id}/pay",
        headers=_auth(seeker_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "captured"
    assert resp.json()["amount"] == 25_000

    history = client.get("/api/v1/payments/history", headers=_auth(seeker_token))
    assert history.status_code == 200, history.text
    payment = next(row for row in history.json() if row["inspection_id"] == inspection_id)
    assert payment["amount"] == 25_000
    assert payment["fanecto_fee"] == 5_000
    assert payment["inspector_share"] == 20_000

    # conversation created on payment
    resp = client.get(f"/api/v1/inspections/{inspection_id}", headers=_auth(seeker_token))
    assert resp.json()["conversation_id"]
    assert resp.json()["chat_unlocked"] is True

    # landlord approves access
    resp = client.post(
        f"/api/v1/inspections/{inspection_id}/access",
        json={"decision": "approve"},
        headers=_auth(landlord_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "confirmed"
    assert resp.json()["property_authorization_status"] == "approved"
    assert resp.json()["latest_quote"]["id"] == quote_id

    # inspector submits report
    report_body = {
        "verdict": "good",
        "rooms": 2,
        "issues": ["minor paint chips"],
        "notes": "Landlord present during visit",
    }
    resp = client.post(
        f"/api/v1/inspections/{inspection_id}/report",
        json={"body": report_body},
        headers=_auth(inspector_token),
    )
    assert resp.status_code == 200, resp.text
    report_id = resp.json()["report_id"]

    # report readable by seeker, inspector and landlord
    for token in (seeker_token, inspector_token, landlord_token):
        resp = client.get(
            f"/api/v1/inspections/{inspection_id}/report", headers=_auth(token)
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["report_id"] == report_id
        assert body["inspection_id"] == inspection_id
        assert body["body"] == report_body
        assert body["status"] == "ready"
        assert body["submitted_at"]

    # unrelated user → 403 (viewer rule identical to GET /inspections/{id})
    other_token, _ = _register(client, "seeker")
    resp = client.get(
        f"/api/v1/inspections/{inspection_id}/report", headers=_auth(other_token)
    )
    assert resp.status_code == 403

    # no report yet on an inspection without one → 404
    resp = client.get(
        f"/api/v1/inspections/{uuid.uuid4()}/report", headers=_auth(seeker_token)
    )
    assert resp.status_code == 404


def test_report_404_when_inspection_has_no_report(client):
    seeker_token, seeker = _register(client, "seeker")
    inspector_token, inspector = _register(client, "inspector")
    landlord_token, _ = _register(client, "landlord")
    prop_id = _published_property(client, landlord_token)

    resp = client.post(
        "/api/v1/inspections/requests",
        json={"property_id": prop_id, "inspector_id": inspector["id"]},
        headers=_auth(seeker_token),
    )
    inspection_id = resp.json()["id"]

    # viewer is allowed but no report row exists yet
    resp = client.get(
        f"/api/v1/inspections/{inspection_id}/report", headers=_auth(seeker_token)
    )
    assert resp.status_code == 404


def test_notifications_emitted_and_read_endpoint(client):
    ctx = _full_chain(client)
    seeker_token = ctx["seeker_token"]
    inspector_token = ctx["inspector_token"]
    quote_id = ctx["quote"]["id"]

    # after quote creation the seeker sees the quote notification
    resp = client.get("/api/v1/notifications", headers=_auth(seeker_token))
    assert resp.status_code == 200
    titles = [n["title"] for n in resp.json()]
    assert "Inspection quote received" in titles
    quote_notif = next(n for n in resp.json() if n["title"] == "Inspection quote received")
    assert quote_notif["read"] is False
    assert quote_notif["kind"] == "inspection"
    assert quote_notif["link"] == "/inspections"

    # marking it read
    resp = client.post(
        f"/api/v1/notifications/{quote_notif['id']}/read", headers=_auth(seeker_token)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["read"] is True
    assert resp.json()["title"] == "Inspection quote received"

    resp = client.get("/api/v1/notifications", headers=_auth(seeker_token))
    updated = next(n for n in resp.json() if n["id"] == quote_notif["id"])
    assert updated["read"] is True

    # a foreign notification id → 404 (no information leak)
    # seeker's notification is foreign to the inspector
    resp = client.post(
        f"/api/v1/notifications/{quote_notif['id']}/read", headers=_auth(inspector_token)
    )
    assert resp.status_code == 404

    # unknown id → 404
    resp = client.post(
        f"/api/v1/notifications/{uuid.uuid4()}/read", headers=_auth(seeker_token)
    )
    assert resp.status_code == 404

    # accepting the quote notifies the inspector
    resp = client.post(
        f"/api/v1/inspections/quotes/{quote_id}/respond",
        json={"action": "accept"},
        headers=_auth(seeker_token),
    )
    assert resp.status_code == 200
    resp = client.get("/api/v1/notifications", headers=_auth(inspector_token))
    assert "Quote accepted" in [n["title"] for n in resp.json()]


def test_declined_access_notifies_inspector_and_seeker(client):
    ctx = _full_chain(client)
    seeker_token = ctx["seeker_token"]
    inspector_token = ctx["inspector_token"]
    landlord_token = ctx["landlord_token"]
    inspection_id = ctx["inspection_id"]
    quote_id = ctx["quote"]["id"]

    resp = client.post(
        f"/api/v1/inspections/quotes/{quote_id}/respond",
        json={"action": "accept"},
        headers=_auth(seeker_token),
    )
    assert resp.status_code == 200
    resp = client.post(
        f"/api/v1/inspections/quotes/{quote_id}/pay", headers=_auth(seeker_token)
    )
    assert resp.status_code == 200

    resp = client.post(
        f"/api/v1/inspections/{inspection_id}/access",
        json={"decision": "decline"},
        headers=_auth(landlord_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "access_declined"
    assert resp.json()["refund_status"] == "initiated"

    resp = client.get("/api/v1/notifications", headers=_auth(inspector_token))
    titles = [n["title"] for n in resp.json()]
    assert any(t.startswith("Property access decision: decline") for t in titles)

    resp = client.get("/api/v1/notifications", headers=_auth(seeker_token))
    titles = [n["title"] for n in resp.json()]
    assert "Inspection refunded — access declined" in titles


def test_report_submission_notifies_seeker(client):
    ctx = _full_chain(client)
    seeker_token = ctx["seeker_token"]
    inspector_token = ctx["inspector_token"]
    landlord_token = ctx["landlord_token"]
    inspection_id = ctx["inspection_id"]
    quote_id = ctx["quote"]["id"]

    client.post(
        f"/api/v1/inspections/quotes/{quote_id}/respond",
        json={"action": "accept"},
        headers=_auth(seeker_token),
    )
    client.post(
        f"/api/v1/inspections/quotes/{quote_id}/pay", headers=_auth(seeker_token)
    )
    client.post(
        f"/api/v1/inspections/{inspection_id}/access",
        json={"decision": "approve"},
        headers=_auth(landlord_token),
    )
    resp = client.post(
        f"/api/v1/inspections/{inspection_id}/report",
        json={"body": {"verdict": "ok"}},
        headers=_auth(inspector_token),
    )
    assert resp.status_code == 200, resp.text

    resp = client.get("/api/v1/notifications", headers=_auth(seeker_token))
    assert "Inspection report ready" in [n["title"] for n in resp.json()]


def test_inspection_detail_forbidden_for_unrelated_user(client):
    ctx = _full_chain(client)
    other_token, _ = _register(client, "seeker")
    resp = client.get(
        f"/api/v1/inspections/{ctx['inspection_id']}", headers=_auth(other_token)
    )
    assert resp.status_code == 403
