"""Inspection cancellation, full refunds before property authorization, and payout blocking."""

import os
import sqlite3

from test_inspection_api import _auth, _full_chain, _register


def _db():
    url = os.environ["DATABASE_URL"]
    path = url.split("///", 1)[1]
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _pay_and_await_access(client, ctx):
    resp = client.post(
        f"/api/v1/inspections/quotes/{ctx['quote']['id']}/respond",
        json={"action": "accept"},
        headers=_auth(ctx["seeker_token"]),
    )
    assert resp.status_code == 200, resp.text
    resp = client.post(
        f"/api/v1/inspections/quotes/{ctx['quote']['id']}/pay",
        headers=_auth(ctx["seeker_token"]),
    )
    assert resp.status_code == 200, resp.text
    detail = client.get(
        f"/api/v1/inspections/{ctx['inspection_id']}",
        headers=_auth(ctx["seeker_token"]),
    )
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["status"] == "awaiting_property_authorization"
    assert body["can_cancel"] is True
    assert body["full_refund_if_cancelled"] is True
    assert body["refund_eligible"] is True
    assert body["refund_amount"] == 25_000
    return body


def _refunds_for(inspection_id: str) -> list[sqlite3.Row]:
    conn = _db()
    try:
        return list(
            conn.execute(
                "SELECT refunds.* FROM refunds WHERE inspection_id = ?",
                (inspection_id,),
            )
        )
    finally:
        conn.close()


def _payment_for(inspection_id: str) -> sqlite3.Row:
    conn = _db()
    try:
        row = conn.execute(
            "SELECT * FROM payments WHERE inspection_id = ? AND kind = 'inspection'",
            (inspection_id,),
        ).fetchone()
        assert row is not None
        return row
    finally:
        conn.close()


def test_student_cancels_awaiting_authorization_full_refund_and_payout_blocked(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    inspection_id = ctx["inspection_id"]

    resp = client.post(
        f"/api/v1/inspections/{inspection_id}/cancel",
        json={"reason": "Student cancelled unfinished inspection"},
        headers=_auth(ctx["seeker_token"]),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "cancelled"
    assert body["cancelled"] is True
    assert body["can_cancel"] is False
    assert body["refund_eligible"] is True
    assert body["refund_amount"] == 25_000
    assert body["refund_status"] in {"initiated", "processing", "refunded"}
    assert body["payout_status"] == "not_applicable"
    assert body["cancellation_reason"] == "Student cancelled unfinished inspection"

    refunds = _refunds_for(inspection_id)
    assert len(refunds) == 1
    assert refunds[0]["amount"] == 25_000
    payment = _payment_for(inspection_id)
    assert payment["status"] in {"refunded", "refund_pending"}
    assert payment["amount"] == 25_000

    again = client.post(
        f"/api/v1/inspections/{inspection_id}/cancel",
        headers=_auth(ctx["seeker_token"]),
    )
    assert again.status_code == 200, again.text
    assert again.json()["status"] == "cancelled"
    assert len(_refunds_for(inspection_id)) == 1

    start = client.post(
        f"/api/v1/inspections/{inspection_id}/start",
        headers=_auth(ctx["inspector_token"]),
    )
    assert start.status_code == 409


def test_landlord_cancels_awaiting_authorization_full_refund(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    inspection_id = ctx["inspection_id"]

    resp = client.post(
        f"/api/v1/inspections/{inspection_id}/cancel",
        json={"reason": "Landlord cannot host the visit"},
        headers=_auth(ctx["landlord_token"]),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "cancelled"
    assert body["refund_amount"] == 25_000
    assert body["payout_status"] == "not_applicable"
    refunds = _refunds_for(inspection_id)
    assert len(refunds) == 1
    assert refunds[0]["amount"] == 25_000
    assert refunds[0]["reason"] == "cancelled_before_property_authorization"


def test_managing_agent_cancels_awaiting_authorization_full_refund(client):
    ctx = _full_chain(client)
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

    _pay_and_await_access(client, ctx)
    resp = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/cancel",
        headers=_auth(agent_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"
    assert resp.json()["refund_amount"] == 25_000
    assert len(_refunds_for(ctx["inspection_id"])) == 1


def test_unrelated_user_cannot_cancel_someone_elses_inspection(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    other_token, _ = _register(client, "student")
    resp = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/cancel",
        headers=_auth(other_token),
    )
    assert resp.status_code == 403
    detail = client.get(
        f"/api/v1/inspections/{ctx['inspection_id']}",
        headers=_auth(ctx["seeker_token"]),
    )
    assert detail.json()["status"] == "awaiting_property_authorization"
    assert _refunds_for(ctx["inspection_id"]) == []


def test_completed_inspection_cannot_be_cancelled(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    inspection_id = ctx["inspection_id"]
    approved = client.post(
        f"/api/v1/inspections/{inspection_id}/access",
        json={"decision": "approve"},
        headers=_auth(ctx["landlord_token"]),
    )
    assert approved.status_code == 200, approved.text
    report = client.post(
        f"/api/v1/inspections/{inspection_id}/report",
        json={"body": {"verdict": "ok"}},
        headers=_auth(ctx["inspector_token"]),
    )
    assert report.status_code == 200, report.text
    detail = client.get(
        f"/api/v1/inspections/{inspection_id}",
        headers=_auth(ctx["seeker_token"]),
    )
    assert detail.json()["can_cancel"] is False
    resp = client.post(
        f"/api/v1/inspections/{inspection_id}/cancel",
        headers=_auth(ctx["seeker_token"]),
    )
    assert resp.status_code == 409
    assert _refunds_for(inspection_id) == []


def test_cancel_after_authorization_does_not_auto_refund(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    inspection_id = ctx["inspection_id"]
    approved = client.post(
        f"/api/v1/inspections/{inspection_id}/access",
        json={"decision": "approve"},
        headers=_auth(ctx["landlord_token"]),
    )
    assert approved.status_code == 200, approved.text
    detail = client.get(
        f"/api/v1/inspections/{inspection_id}",
        headers=_auth(ctx["seeker_token"]),
    )
    assert detail.json()["can_cancel"] is True
    assert detail.json()["full_refund_if_cancelled"] is False

    resp = client.post(
        f"/api/v1/inspections/{inspection_id}/cancel",
        headers=_auth(ctx["seeker_token"]),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "cancelled"
    assert body["refund_eligible"] is False
    assert body["refund_amount"] == 0
    assert body["payout_status"] == "not_applicable"
    assert _refunds_for(inspection_id) == []


def test_unpaid_inspection_can_be_cancelled_without_refund(client):
    seeker_token, seeker = _register(client, "student")
    inspector_token, inspector = _register(client, "inspector")
    landlord_token, _ = _register(client, "landlord")
    from test_inspection_api import _published_property

    prop_id = _published_property(client, landlord_token)
    created = client.post(
        "/api/v1/inspections/requests",
        json={"property_id": prop_id, "inspector_id": inspector["id"]},
        headers=_auth(seeker_token),
    )
    inspection_id = created.json()["id"]
    resp = client.post(
        f"/api/v1/inspections/{inspection_id}/cancel",
        headers=_auth(seeker_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"
    assert resp.json()["refund_amount"] == 0
    assert _refunds_for(inspection_id) == []


def test_inspector_can_cancel_before_report(client):
    ctx = _full_chain(client)
    _pay_and_await_access(client, ctx)
    resp = client.post(
        f"/api/v1/inspections/{ctx['inspection_id']}/cancel",
        headers=_auth(ctx["inspector_token"]),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"
    assert resp.json()["refund_amount"] == 25_000
