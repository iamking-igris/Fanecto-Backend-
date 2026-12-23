"""Remaining agent-side backend gaps: availability, notifications, payouts,
proposals, service areas, legacy rent assignment, and inspection reports."""

import os
import sqlite3
import uuid

from app.core.config import get_settings
from test_inspection_api import _auth, _full_chain, _published_property, _register
from test_listing_lifecycle import _create, _headers, _publish
from rent_helpers import decide, offer


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _sql(statement: str, params: tuple = ()) -> None:
    url = os.environ["DATABASE_URL"]
    path = url.split("///", 1)[1]
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _enable_payouts(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "payout_test_enabled", True)
    monkeypatch.setattr(settings, "payment_secret_key", "sk_test_fixture")
    monkeypatch.setattr(settings, "environment", "development")


def _week_payload(**overrides) -> dict:
    days = []
    for day in DAYS:
        enabled = day != "sun"
        days.append(
            {
                "day": day,
                "enabled": enabled,
                "slots": [{"id": f"{day}-am", "start": "09:00", "end": "12:00"}] if enabled else [],
                "notes": "Campus viewings" if day == "mon" else "",
            }
        )
    payload = {
        "status": "open",
        "accepting_enquiries": True,
        "days": days,
        "notes": "Available for landlord meetings this week.",
        "service_areas": [" Yaba ", "yaba", "Akoka"],
    }
    payload.update(overrides)
    return payload


def test_agent_availability_defaults_round_trip_and_frontend_toggles(client):
    agent_token, agent = _register(client, "agent")
    landlord_token, _ = _register(client, "landlord")
    path = "/api/v1/agents/me/availability"

    assert client.get(path).status_code == 401
    assert client.get(path, headers=_auth(landlord_token)).status_code == 403

    initial = client.get(path, headers=_auth(agent_token))
    assert initial.status_code == 200, initial.text
    body = initial.json()
    assert body["status"] == "not_configured"
    assert body["accepting_enquiries"] is False
    assert body["on"] is False
    assert [row["day"] for row in body["days"]] == list(DAYS)
    assert all(row["enabled"] is False and row["slots"] == [] for row in body["days"])
    assert body["day_toggles"]["Mon"] is False
    assert body["updated_at"] is None
    assert body["service_areas"] == []

    saved = client.put(path, json=_week_payload(), headers=_auth(agent_token))
    assert saved.status_code == 200, saved.text
    stored = saved.json()
    assert stored["status"] == "open"
    assert stored["on"] is True
    assert stored["service_areas"] == ["Yaba", "Akoka"]
    assert stored["days"][0]["slots"][0]["start"] == "09:00"
    assert stored["days"][0]["notes"] == "Campus viewings"
    assert stored["week"]["mon"]["enabled"] is True
    assert stored["updated_at"]
    again = client.get(path, headers=_auth(agent_token))
    assert again.json()["notes"] == stored["notes"]
    me = client.get("/api/v1/auth/me", headers=_auth(agent_token)).json()
    assert me["service_areas"] == ["Yaba", "Akoka"]

    toggles = client.put(
        path,
        json={
            "on": True,
            "days": {
                "Mon": True,
                "Tue": True,
                "Wed": True,
                "Thu": True,
                "Fri": True,
                "Sat": False,
                "Sun": False,
            },
        },
        headers=_auth(agent_token),
    )
    assert toggles.status_code == 200, toggles.text
    assert toggles.json()["day_toggles"] == {
        "Mon": True,
        "Tue": True,
        "Wed": True,
        "Thu": True,
        "Fri": True,
        "Sat": False,
        "Sun": False,
    }
    assert toggles.json()["status"] == "open"

    bad = _week_payload()
    bad["days"][0]["slots"].append({"id": "overlap", "start": "11:00", "end": "13:00"})
    assert client.put(path, json=bad, headers=_auth(agent_token)).status_code == 422
    paused = client.put(
        path,
        json={"status": "paused", "days": {label: False for label in ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]}},
        headers=_auth(agent_token),
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["status"] == "paused"
    assert paused.json()["accepting_enquiries"] is False


def test_agent_service_areas_persist_on_profile_endpoints(client):
    agent_token, agent = _register(client, "agent")
    landlord_token, _ = _register(client, "landlord")
    student_token, _ = _register(client, "student")

    assert client.get("/api/v1/auth/me", headers=_auth(agent_token)).json()["service_areas"] == []
    denied = client.patch(
        "/api/v1/auth/me",
        json={"service_areas": ["Yaba"]},
        headers=_auth(landlord_token),
    )
    assert denied.status_code == 422

    saved = client.patch(
        "/api/v1/auth/me",
        json={"service_areas": [" Yaba ", "yaba", "Surulere"]},
        headers=_auth(agent_token),
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["service_areas"] == ["Yaba", "Surulere"]
    me = client.get("/api/v1/auth/me", headers=_auth(agent_token)).json()
    assert me["service_areas"] == ["Yaba", "Surulere"]

    profile = client.get(f"/api/v1/profiles/{agent['id']}", headers=_auth(student_token))
    assert profile.status_code == 200, profile.text
    assert profile.json()["service_areas"] == ["Yaba", "Surulere"]

    cleared = client.patch(
        "/api/v1/auth/me",
        json={"service_areas": []},
        headers=_auth(agent_token),
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["service_areas"] == []
    too_long = client.patch(
        "/api/v1/auth/me",
        json={"service_areas": ["x" * 121]},
        headers=_auth(agent_token),
    )
    assert too_long.status_code == 422


def _activate_management(client, landlord, agent, agent_id, property_id):
    created = client.post(
        "/api/v1/agreements",
        json={
            "property_id": property_id,
            "agent_id": agent_id,
            "commission": 10,
            "responsibilities": "Manage enquiries",
        },
        headers=_headers(landlord),
    )
    assert created.status_code == 201, created.text
    accepted = client.post(
        f"/api/v1/agreements/{created.json()['id']}/decision",
        json={"action": "accept", "version": 1},
        headers=_headers(agent),
    )
    assert accepted.status_code == 200, accepted.text
    return accepted.json()


def test_agent_can_propose_agreement_and_load_proposal_options(client):
    landlord, landlord_id = _register_listing(client, "landlord")
    agent, agent_id = _register_listing(client, "agent")
    other_agent, other_agent_id = _register_listing(client, "agent")
    student, _ = _register_listing(client, "student")
    prop = _create(client, landlord, title="Agent pitch listing")
    pid = prop["id"]
    _publish(client, landlord, pid)

    denied = client.get("/api/v1/agreements/proposal-options", headers=_headers(student))
    assert denied.status_code == 403

    options = client.get("/api/v1/agreements/proposal-options", headers=_headers(agent))
    assert options.status_code == 200, options.text
    payload = options.json()
    assert payload["agent_id"] == agent_id
    assert payload["can_propose"] is True
    assert any(row["id"] == pid and row["can_propose_agreement"] for row in payload["properties"])
    assert any(row["id"] == landlord_id for row in payload["landlords"])
    assert payload["agents"][0]["id"] == agent_id

    chat = client.post(f"/api/v1/agreements/chat/{landlord_id}", headers=_headers(agent))
    assert chat.status_code == 200, chat.text
    prefilled = client.get(
        "/api/v1/agreements/proposal-options",
        params={
            "property_id": pid,
            "landlord_id": landlord_id,
            "conversation_id": chat.json()["id"],
        },
        headers=_headers(agent),
    )
    assert prefilled.status_code == 200, prefilled.text
    assert prefilled.json()["property"]["id"] == pid
    assert prefilled.json()["landlord"]["id"] == landlord_id
    assert prefilled.json()["can_propose"] is True

    created = client.post(
        "/api/v1/agreements",
        json={
            "property_id": pid,
            "commission": 12,
            "responsibilities": "Handle viewings and tenant questions.",
            "conversation_id": chat.json()["id"],
        },
        headers=_headers(agent),
    )
    assert created.status_code == 201, created.text
    agreement = created.json()
    assert agreement["proposer_id"] == agent_id
    assert agreement["landlord_id"] == landlord_id
    assert agreement["agent_id"] == agent_id
    assert agreement["status"] == "pending"
    assert agreement["commission"] == 12

    assert client.post(
        f"/api/v1/agreements/{agreement['id']}/decision",
        json={"action": "accept", "version": 1},
        headers=_headers(agent),
    ).status_code == 409

    counter = client.post(
        f"/api/v1/agreements/{agreement['id']}/decision",
        json={
            "action": "counter",
            "version": 1,
            "terms": {"commission": 8, "responsibilities": "Viewings only"},
        },
        headers=_headers(landlord),
    )
    assert counter.status_code == 200, counter.text
    accepted = client.post(
        f"/api/v1/agreements/{agreement['id']}/decision",
        json={"action": "accept", "version": 2},
        headers=_headers(agent),
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "active"

    blocked = client.get(
        "/api/v1/agreements/proposal-options",
        params={"property_id": pid},
        headers=_headers(agent),
    )
    assert blocked.status_code == 200
    assert blocked.json()["can_propose"] is False
    assert client.post(
        "/api/v1/agreements",
        json={"property_id": pid, "agent_id": other_agent_id},
        headers=_headers(other_agent),
    ).status_code == 409
    assert client.post(
        "/api/v1/agreements",
        json={"property_id": pid, "agent_id": agent_id},
        headers=_headers(other_agent),
    ).status_code == 403

    landlord_options = client.get("/api/v1/agreements/proposal-options", headers=_headers(landlord))
    assert landlord_options.status_code == 200, landlord_options.text
    assert "properties" in landlord_options.json()
    assert "agents" in landlord_options.json()


def _register_listing(client, role: str):
    from test_listing_lifecycle import _register as register_pair

    return register_pair(client, role)


def test_legacy_manual_agent_stays_on_rent_record(client):
    landlord, landlord_id = _register_listing(client, "landlord")
    agent, agent_id = _register_listing(client, "agent")
    student, student_id = _register_listing(client, "student")
    prop = _create(client, landlord, title="Legacy assigned flat")
    pid = prop["id"]
    _publish(client, landlord, pid)
    _sql("UPDATE properties SET agent_user_id=? WHERE id=?", (agent_id, pid))

    chat = offer(client, student, pid)
    created = client.post(
        "/api/v1/payments/rent-requests",
        json={
            **chat,
            "property_id": pid,
            "to_user_id": student_id,
            "annual_rent": 200_000,
        },
        headers=_headers(landlord),
    )
    assert created.status_code == 200, created.text
    req = created.json()
    assert req["management_participant"] is True
    assert req["agent_commission"] == 0
    assert req["net_rent"] == 200_000

    listed = client.get("/api/v1/payments/rent-requests", headers=_headers(landlord)).json()
    row = next(item for item in listed if item["id"] == req["id"])
    assert row["agent_commission"] == 0

    assert decide(client, student, req["id"]).status_code == 200
    paid = client.post(
        f"/api/v1/payments/rent-requests/{req['id']}/pay",
        headers=_headers(student),
    )
    assert paid.status_code == 200, paid.text

    agent_rows = client.get("/api/v1/payments/rent-requests", headers=_headers(agent)).json()
    agent_row = next(item for item in agent_rows if item["id"] == req["id"])
    assert agent_row["agent_commission"] == 0
    assert agent_row["management_participant"] is True

    conn = sqlite3.connect(os.environ["DATABASE_URL"].split("///", 1)[1])
    try:
        stored = conn.execute(
            "SELECT management_agent_id, management_commission FROM rent_payment_requests WHERE id=?",
            (req["id"],),
        ).fetchone()
        payment = conn.execute(
            "SELECT rental_agent_id, management_commission FROM payments WHERE id=?",
            (paid.json()["payment_id"],),
        ).fetchone()
    finally:
        conn.close()
    assert stored == (agent_id, 0)
    assert payment == (agent_id, 0)
    assert landlord_id


def test_agent_payout_ledger_includes_commission_and_pending_rows(client, monkeypatch):
    _enable_payouts(monkeypatch)
    landlord, _ = _register_listing(client, "landlord")
    agent, agent_id = _register_listing(client, "agent")
    student, student_id = _register_listing(client, "student")
    prop = _create(client, landlord, title="Commission ledger flat")
    pid = prop["id"]
    _publish(client, landlord, pid)
    _activate_management(client, landlord, agent, agent_id, pid)

    rental = offer(client, student, pid)
    created = client.post(
        "/api/v1/payments/rent-requests",
        json={**rental, "property_id": pid, "to_user_id": student_id, "annual_rent": 100_000},
        headers=_headers(agent),
    )
    assert created.status_code == 200, created.text
    req = created.json()
    assert req["agent_commission"] == 10_000
    assert decide(client, student, req["id"]).status_code == 200
    paid = client.post(
        f"/api/v1/payments/rent-requests/{req['id']}/pay",
        headers=_headers(student),
    )
    assert paid.status_code == 200, paid.text

    mine = client.get("/api/v1/payouts/me", headers=_headers(agent))
    assert mine.status_code == 200, mine.text
    body = mine.json()
    assert body["mode"] == "test"
    assert "account" in body and "history" in body
    assert body["total_commission_earned"] == 10_000
    assert body["pending_payout_total"] == 10_000
    assert body["paid_out_total"] == 0
    ledger = next(row for row in body["commission_ledger"] if row["rental_id"] == req["id"])
    assert ledger["property_id"] == pid
    assert ledger["property_title"] == "Commission ledger flat"
    assert ledger["rent_amount"] == 100_000
    assert ledger["agent_commission"] == 10_000
    assert ledger["status"] == "awaiting_approval"
    pending = next(row for row in body["pending_payouts"] if row["rental_id"] == req["id"])
    assert pending["amount"] == 10_000
    assert pending["property_id"] == pid
    assert pending["status"] == "awaiting_approval"

    landlord_mine = client.get("/api/v1/payouts/me", headers=_headers(landlord))
    assert landlord_mine.status_code == 200, landlord_mine.text
    assert landlord_mine.json()["commission_ledger"] == []
    assert "pending_payouts" in landlord_mine.json()


def _complete_managed_inspection(client):
    landlord_token, landlord = _register(client, "landlord")
    agent_token, agent = _register(client, "agent")
    seeker_token, seeker = _register(client, "seeker")
    inspector_token, inspector = _register(client, "inspector")
    prop_id = _published_property(client, landlord_token)
    _activate_management(client, landlord_token, agent_token, agent["id"], prop_id)

    requested = client.post(
        "/api/v1/inspections/requests",
        json={"property_id": prop_id, "inspector_id": inspector["id"]},
        headers=_auth(seeker_token),
    )
    assert requested.status_code == 200, requested.text
    inspection_id = requested.json()["id"]
    quote = client.post(
        "/api/v1/inspections/quotes",
        json={
            "inspection_id": inspection_id,
            "scheduled_at": "2099-01-15T10:00:00+00:00",
            "inspection_fee": 20_000,
            "transport_fee": 5_000,
        },
        headers=_auth(inspector_token),
    )
    assert quote.status_code == 200, quote.text
    assert client.post(
        f"/api/v1/inspections/quotes/{quote.json()['id']}/respond",
        json={"action": "accept"},
        headers=_auth(seeker_token),
    ).status_code == 200
    assert client.post(
        f"/api/v1/inspections/quotes/{quote.json()['id']}/pay",
        headers=_auth(seeker_token),
    ).status_code == 200
    return {
        "inspection_id": inspection_id,
        "property_id": prop_id,
        "landlord_token": landlord_token,
        "agent_token": agent_token,
        "seeker_token": seeker_token,
        "inspector_token": inspector_token,
        "landlord": landlord,
        "agent": agent,
        "seeker": seeker,
        "inspector": inspector,
    }


def test_role_aware_inspection_notification_links(client):
    ctx = _complete_managed_inspection(client)
    inspection_id = ctx["inspection_id"]

    def links(token, title):
        rows = client.get("/api/v1/notifications", headers=_auth(token)).json()
        return [row["link"] for row in rows if row["title"] == title]

    assert links(ctx["inspector_token"], "New inspection request") == ["/inspector/inspections"]
    assert links(ctx["seeker_token"], "Inspection quote received") == ["/inspections"]
    assert links(ctx["inspector_token"], "Quote accepted") == ["/inspector/inspections"]
    assert links(ctx["landlord_token"], "Inspection awaiting property access") == ["/landlord/inspections"]
    assert links(ctx["agent_token"], "Inspection awaiting property access") == ["/agent/inspections"]

    suggested = client.post(
        f"/api/v1/inspections/{inspection_id}/suggest-time",
        json={"suggested_date": "2099-02-01", "suggested_time": "11:00:00", "note": "Morning works"},
        headers=_auth(ctx["agent_token"]),
    )
    assert suggested.status_code == 200, suggested.text
    assert links(ctx["landlord_token"], "Inspection time suggested") == ["/landlord/inspections"]
    assert links(ctx["inspector_token"], "Inspection time suggested") == ["/inspector/inspections"]
    assert links(ctx["seeker_token"], "Inspection time suggested") == ["/inspections"]

    cancelled = client.post(
        f"/api/v1/inspections/{inspection_id}/cancel",
        json={"reason": "Plans changed"},
        headers=_auth(ctx["seeker_token"]),
    )
    assert cancelled.status_code == 200, cancelled.text
    assert links(ctx["landlord_token"], "Inspection cancelled") == ["/landlord/inspections"]
    assert links(ctx["agent_token"], "Inspection cancelled") == ["/agent/inspections"]
    assert links(ctx["inspector_token"], "Inspection cancelled") == ["/inspector/inspections"]


def test_agent_and_landlord_can_read_completed_inspection_report(client):
    ctx = _complete_managed_inspection(client)
    inspection_id = ctx["inspection_id"]
    job = f"/api/v1/inspections/{inspection_id}"
    assert client.post(
        job + "/access",
        json={"decision": "approve"},
        headers=_auth(ctx["agent_token"]),
    ).status_code == 200
    report_body = {"verdict": "good", "notes": "Agent-managed visit"}
    submitted = client.post(
        job + "/report",
        json={"body": report_body},
        headers=_auth(ctx["inspector_token"]),
    )
    assert submitted.status_code == 200, submitted.text

    for token in (ctx["landlord_token"], ctx["agent_token"], ctx["seeker_token"], ctx["inspector_token"]):
        resp = client.get(job + "/report", headers=_auth(token))
        assert resp.status_code == 200, resp.text
        assert resp.json()["body"] == report_body
        assert resp.json()["status"] == "ready"
        assert resp.headers["cache-control"] == "private, no-store"

    outsider_token, _ = _register(client, "agent")
    assert client.get(job + "/report", headers=_auth(outsider_token)).status_code == 403
    landlord_outsider, _ = _register(client, "landlord")
    assert client.get(job + "/report", headers=_auth(landlord_outsider)).status_code == 403


def test_unmanaged_landlord_report_access_still_works(client):
    ctx = _full_chain(client)
    inspection_id = ctx["inspection_id"]
    assert client.post(
        f"/api/v1/inspections/quotes/{ctx['quote']['id']}/respond",
        json={"action": "accept"},
        headers=_auth(ctx["seeker_token"]),
    ).status_code == 200
    assert client.post(
        f"/api/v1/inspections/quotes/{ctx['quote']['id']}/pay",
        headers=_auth(ctx["seeker_token"]),
    ).status_code == 200
    assert client.post(
        f"/api/v1/inspections/{inspection_id}/access",
        json={"decision": "approve"},
        headers=_auth(ctx["landlord_token"]),
    ).status_code == 200
    assert client.post(
        f"/api/v1/inspections/{inspection_id}/report",
        json={"body": {"notes": "Landlord listing"}},
        headers=_auth(ctx["inspector_token"]),
    ).status_code == 200
    report = client.get(
        f"/api/v1/inspections/{inspection_id}/report",
        headers=_auth(ctx["landlord_token"]),
    )
    assert report.status_code == 200, report.text
    assert report.json()["body"]["notes"] == "Landlord listing"
