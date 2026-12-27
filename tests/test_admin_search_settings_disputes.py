"""Admin global search, platform settings, and disputes & reports centre."""

import os
import sqlite3
import uuid
from datetime import datetime, timezone

from test_frontend_contract import _auth, _db_exec, _register
from test_property_units import _create, _publish
from rent_helpers import offer

ROOT = "/api/v1/admin"


def _admin(client):
    token, user = _register(client, "seeker", first="Root", last="Admin")
    _db_exec("UPDATE users SET role='admin', verification_status='verified' WHERE id=?", (user["id"],))
    user["role"] = "admin"
    return token, user


def _db():
    path = os.environ["DATABASE_URL"].split("///", 1)[1]
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def test_search_min_length_and_non_admin_forbidden(client):
    admin_token, _ = _admin(client)
    student_token, _ = _register(client, "student")
    assert client.get(ROOT + "/search", params={"q": "a"}, headers=_auth(admin_token)).status_code == 422
    assert client.get(ROOT + "/search", params={"q": "ada"}, headers=_auth(student_token)).status_code == 403
    assert client.get(ROOT + "/search", params={"q": "ada"}).status_code == 401


def test_search_across_groups_and_ranking(client):
    admin_token, _ = _admin(client)
    headers = _auth(admin_token)
    seeker_token, seeker = _register(client, "student", first="Ada", last="Okoro")
    landlord_token, landlord = _register(client, "landlord", first="Musa", last="Kano")
    other_token, other = _register(client, "student", first="Adaeze", last="Nwosu")
    prop = _create(client, landlord_token, title="Lekki Garden Flat")
    _publish(client, landlord_token, prop["id"])

    conn = _db()
    try:
        payment_id = str(uuid.uuid4())
        reference = "PSK-ADA-" + payment_id[:8]
        conn.execute(
            """INSERT INTO payments (id, kind, payer_id, amount, currency, status, provider,
               idempotency_key, fanecto_fee, inspector_share, provider_reference, created_at, updated_at)
               VALUES (?, 'rental', ?, 150000, 'NGN', 'captured', 'mock', ?, 7500, 0, ?,
               CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (payment_id, seeker["id"], "idem-" + payment_id, reference),
        )
        inspection_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO inspections (id, property_id, seeker_id, inspector_id, status, fee_total, chat_unlocked,
               property_authorization_status, report_status, payout_status, reschedule_status, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'requested', 0, 0, 'pending', 'not_submitted', 'not_applicable', 'none',
               CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (inspection_id, prop["id"], seeker["id"], landlord["id"]),
        )
        ticket_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO support_tickets (id, user_id, category, subject, description, status, created_at, updated_at)
               VALUES (?, ?, 'billing', 'Ada cannot pay rent', 'Need help with checkout', 'submitted',
               CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (ticket_id, seeker["id"]),
        )
        agreement_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO agent_agreements (id, landlord_id, agent_id, property_id, status, commission_value, version, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'pending', 10, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (agreement_id, landlord["id"], other["id"], prop["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    opened = client.post(
        "/api/v1/disputes",
        headers=_auth(seeker_token),
        json={
            "type": "dispute",
            "category": "payment",
            "subject": "Ada rent was charged twice",
            "description": "The rent payment looks duplicated.",
            "against_user_id": landlord["id"],
            "property_id": prop["id"],
            "payment_id": payment_id,
        },
    )
    assert opened.status_code == 200, opened.text

    chat = client.post(
        "/api/v1/messages/conversations",
        headers=_auth(seeker_token),
        json={"property_id": prop["id"], "body": "Hello from Ada"},
    )
    assert chat.status_code == 200, chat.text

    by_name = client.get(ROOT + "/search", params={"q": "ada", "limit": 5}, headers=headers)
    assert by_name.status_code == 200, by_name.text
    payload = by_name.json()
    assert payload["q"] == "ada"
    types = {group["type"] for group in payload["groups"]}
    assert "user" in types
    people = next(group for group in payload["groups"] if group["type"] == "user")
    assert people["label"] == "People"
    assert people["items"][0]["href"].startswith("/admin/users/")
    assert people["items"][0]["title"]
    titles = [item["title"] for item in people["items"]]
    assert any("Ada" in title for title in titles)

    exact = client.get(ROOT + "/search", params={"q": seeker["email"]}, headers=headers).json()
    exact_people = next(group for group in exact["groups"] if group["type"] == "user")
    assert exact_people["items"][0]["id"] == seeker["id"]

    listing = client.get(ROOT + "/search", params={"q": "Lekki Garden Flat"}, headers=headers).json()
    listings = next(group for group in listing["groups"] if group["type"] == "property")
    match = next(item for item in listings["items"] if item["id"] == prop["id"])
    assert match["href"] == f"/admin/properties?id={prop['id']}"

    payments = client.get(ROOT + "/search", params={"q": reference}, headers=headers).json()
    pay_group = next(group for group in payments["groups"] if group["type"] == "payment")
    assert pay_group["items"][0]["id"] == payment_id
    assert pay_group["items"][0]["href"] == f"/admin/payments?id={payment_id}"

    inspections = client.get(ROOT + "/search", params={"q": inspection_id}, headers=headers).json()
    assert any(group["type"] == "inspection" for group in inspections["groups"])

    support = client.get(ROOT + "/search", params={"q": "checkout"}, headers=headers).json()
    support_group = next(group for group in support["groups"] if group["type"] == "support")
    assert support_group["items"][0]["href"] == f"/admin/support?ticket={ticket_id}"

    disputes = client.get(ROOT + "/search", params={"q": "duplicated"}, headers=headers).json()
    dispute_group = next(group for group in disputes["groups"] if group["type"] == "dispute")
    assert dispute_group["items"][0]["href"].startswith("/admin/disputes/")

    agreements = client.get(ROOT + "/search", params={"q": "Lekki Garden"}, headers=headers).json()
    assert any(group["type"] in {"property", "agreement"} for group in agreements["groups"])

    conversations = client.get(ROOT + "/search", params={"q": "Okoro"}, headers=headers).json()
    assert conversations["total"] >= 1
    assert other_token and landlord_token


def test_settings_defaults_validation_history_and_live_fee(client):
    admin_token, admin = _admin(client)
    headers = _auth(admin_token)
    student_token, _ = _register(client, "student")
    assert client.get(ROOT + "/settings", headers=_auth(student_token)).status_code == 403

    got = client.get(ROOT + "/settings", headers=headers)
    assert got.status_code == 200, got.text
    body = got.json()
    settings = body["settings"]
    assert settings["fees"]["platform_fee_pct"] == 5.0
    assert settings["fees"]["inspector_fee_pct"] == 20.0
    assert settings["fees"]["agent_commission_min_pct"] == 0
    assert settings["fees"]["agent_commission_max_pct"] == 99
    assert settings["fees"]["agent_commission_default_pct"] == 10
    assert settings["fees"]["roommate_connection_fee_ngn"] == 3000
    assert settings["inspections"]["min_price"] == 1000
    assert settings["listings"]["rapid_duplicate_window_seconds"] == 20
    assert settings["uploads"]["property_image_max_mb"] == 10
    assert settings["rent"]["max_rent_months"] == 120
    assert settings["platform"]["maintenance_mode"] is False
    assert settings["platform"]["signups_enabled"] is True
    keys = {row["key"] for row in body["schema"]}
    assert "fees.platform_fee_pct" in keys
    assert body["updated_at"] is None

    missing_reason = client.patch(ROOT + "/settings", headers=headers, json={"fees": {"platform_fee_pct": 6}})
    assert missing_reason.status_code == 422
    too_high = client.patch(
        ROOT + "/settings",
        headers=headers,
        json={"reason": "try", "fees": {"platform_fee_pct": 80}},
    )
    assert too_high.status_code == 422
    wrong_type = client.patch(
        ROOT + "/settings",
        headers=headers,
        json={"reason": "try", "platform": {"maintenance_mode": "yes"}},
    )
    assert wrong_type.status_code == 422

    patched = client.patch(
        ROOT + "/settings",
        headers=headers,
        json={"reason": "Launch promo fee", "fees": {"platform_fee_pct": 10}},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["settings"]["fees"]["platform_fee_pct"] == 10
    assert patched.json()["updated_by"]["id"] == admin["id"]

    history = client.get(ROOT + "/settings/history", headers=headers)
    assert history.status_code == 200, history.text
    rows = history.json()
    assert rows[0]["reason"] == "Launch promo fee"
    assert rows[0]["actor"]["id"] == admin["id"]
    assert any(change["key"] == "fees.platform_fee_pct" and change["after"] == 10 for change in rows[0]["changes"])

    conn = _db()
    try:
        audit = conn.execute(
            "SELECT action, reason FROM audit_logs WHERE action='settings.update' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        assert audit is not None
        assert "platform_fee_pct" in (audit["reason"] or "")
    finally:
        conn.close()

    public = client.get("/api/v1/platform/config")
    assert public.status_code == 200, public.text
    assert public.json()["platform_fee_pct"] == 10
    assert set(public.json()) >= {
        "maintenance_mode",
        "maintenance_message",
        "signups_enabled",
        "platform_fee_pct",
        "support_email",
        "support_whatsapp",
    }

    owner, owner_user = _register(client, "landlord")
    tenant, tenant_user = _register(client, "student")
    pid = _create(client, owner)["id"]
    _publish(client, owner, pid)
    payload = dict(
        offer(client, tenant, pid),
        property_id=pid,
        to_user_id=tenant_user["id"],
        annual_rent=250000,
        deposit=0,
    )
    sent = client.post("/api/v1/payments/rent-requests", headers=_auth(owner), json=payload)
    assert sent.status_code == 200, sent.text
    assert sent.json()["fanecto_fee"] == 25000


def test_maintenance_mode_and_signups_disabled(client):
    admin_token, _ = _admin(client)
    headers = _auth(admin_token)
    student_token, student = _register(client, "student")

    off = client.patch(
        ROOT + "/settings",
        headers=headers,
        json={"reason": "pause signups", "platform": {"signups_enabled": False}},
    )
    assert off.status_code == 200, off.text
    blocked = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"blocked-{uuid.uuid4().hex[:8]}@test.fanecto",
            "password": "secret123",
            "first_name": "No",
            "last_name": "Signup",
            "role": "student",
        },
    )
    assert blocked.status_code == 403

    maint = client.patch(
        ROOT + "/settings",
        headers=headers,
        json={
            "reason": "deploy",
            "platform": {"maintenance_mode": True, "maintenance_message": "Back soon", "signups_enabled": True},
        },
    )
    assert maint.status_code == 200, maint.text
    public = client.get("/api/v1/platform/config").json()
    assert public["maintenance_mode"] is True
    assert public["maintenance_message"] == "Back soon"
    write = client.patch("/api/v1/auth/me", headers=_auth(student_token), json={"bio": "hello"})
    assert write.status_code == 503
    assert "Back soon" in write.json()["error"]["message"]
    still_admin = client.get(ROOT + "/settings", headers=headers)
    assert still_admin.status_code == 200
    admin_write = client.patch(
        ROOT + "/settings",
        headers=headers,
        json={"reason": "done", "platform": {"maintenance_mode": False, "maintenance_message": ""}},
    )
    assert admin_write.status_code == 200, admin_write.text
    assert student["id"]


def test_disputes_user_and_admin_flow(client):
    admin_token, admin = _admin(client)
    admin_headers = _auth(admin_token)
    opener_token, opener = _register(client, "student", first="Ada", last="Okoro")
    against_token, against = _register(client, "landlord", first="Musa", last="Kano")
    stranger_token, _ = _register(client, "agent")
    landlord_token, _ = _register(client, "landlord")
    prop = _create(client, landlord_token)
    _publish(client, landlord_token, prop["id"])

    created = client.post(
        "/api/v1/disputes",
        headers=_auth(opener_token),
        json={
            "type": "dispute",
            "category": "inspection",
            "subject": "Inspector never arrived",
            "description": "The booked inspection did not happen.",
            "against_user_id": against["id"],
            "property_id": prop["id"],
            "evidence": [],
        },
    )
    assert created.status_code == 200, created.text
    dispute = created.json()
    dispute_id = dispute["id"]
    assert dispute["status"] == "open"
    assert dispute["opened_by"]["id"] == opener["id"]

    mine = client.get("/api/v1/disputes/mine", headers=_auth(opener_token))
    assert mine.status_code == 200
    assert any(row["id"] == dispute_id for row in mine.json())
    against_mine = client.get("/api/v1/disputes/mine", headers=_auth(against_token))
    assert any(row["id"] == dispute_id for row in against_mine.json())

    detail = client.get(f"/api/v1/disputes/{dispute_id}", headers=_auth(against_token))
    assert detail.status_code == 200, detail.text
    assert client.get(f"/api/v1/disputes/{dispute_id}", headers=_auth(stranger_token)).status_code == 403

    reply = client.post(
        f"/api/v1/disputes/{dispute_id}/messages",
        headers=_auth(against_token),
        json={"body": "I can reschedule this week."},
    )
    assert reply.status_code == 200, reply.text
    assert any(item["body"] == "I can reschedule this week." for item in reply.json()["timeline"])

    listed = client.get(ROOT + "/disputes", headers=admin_headers, params={"status": "open", "q": "Inspector"})
    assert listed.status_code == 200, listed.text
    listing = listed.json()
    assert listing["counts"]["open"] >= 1
    assert any(item["id"] == dispute_id for item in listing["items"])
    assert listing["items"][0]["opened_by"]["id"]

    assigned = client.post(
        f"{ROOT}/disputes/{dispute_id}/assign",
        headers=admin_headers,
        json={"admin_id": admin["id"]},
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assigned_to"]["id"] == admin["id"]

    status = client.post(
        f"{ROOT}/disputes/{dispute_id}/status",
        headers=admin_headers,
        json={"status": "investigating", "priority": "high", "note": "Checking the booking"},
    )
    assert status.status_code == 200, status.text
    assert status.json()["status"] == "investigating"
    assert status.json()["priority"] == "high"

    note = client.post(
        f"{ROOT}/disputes/{dispute_id}/note",
        headers=admin_headers,
        json={"body": "Internal: inspector phone is off"},
    )
    assert note.status_code == 200, note.text
    assert any(item["kind"] == "note" and item["visibility"] == "internal" for item in note.json()["timeline"])
    party_view = client.get(f"/api/v1/disputes/{dispute_id}", headers=_auth(opener_token)).json()
    assert all(item["visibility"] != "internal" for item in party_view["timeline"])
    assert all(item["kind"] != "note" for item in party_view["timeline"])

    messaged = client.post(
        f"{ROOT}/disputes/{dispute_id}/message",
        headers=admin_headers,
        json={"body": "We are reviewing this inspection.", "to": "both"},
    )
    assert messaged.status_code == 200, messaged.text
    inbox = client.get("/api/v1/messages/conversations", headers=_auth(opener_token))
    assert inbox.status_code == 200, inbox.text
    conversations = inbox.json() if isinstance(inbox.json(), list) else inbox.json().get("items", inbox.json())
    assert conversations

    conn = _db()
    try:
        payment_id = str(uuid.uuid4())
        review_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO payments (id, kind, payer_id, amount, currency, status, provider,
               idempotency_key, fanecto_fee, inspector_share, created_at, updated_at)
               VALUES (?, 'rental', ?, 80000, 'NGN', 'captured', 'mock', ?, 4000, 0,
               CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (payment_id, opener["id"], "idem-" + payment_id),
        )
        conn.execute(
            """INSERT INTO reviews (id, author_id, target_user_id, target_role, rating, comment, hidden, created_at)
               VALUES (?, ?, ?, 'landlord', 1, 'Bad listing', 0, CURRENT_TIMESTAMP)""",
            (review_id, opener["id"], against["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    resolved = client.post(
        f"{ROOT}/disputes/{dispute_id}/resolve",
        headers=admin_headers,
        json={
            "outcome": "in_favour_of_opener",
            "summary": "Inspection missed; listing unpublished and payment refunded.",
            "actions": {
                "refund_payment_id": payment_id,
                "refund_amount": 80000,
                "suspend_user_id": against["id"],
                "suspend_hours": 24,
                "hide_review_id": review_id,
                "unpublish_property_id": prop["id"],
            },
        },
    )
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    assert body["status"] == "resolved"
    assert body["resolution"]["outcome"] == "in_favour_of_opener"
    conn = _db()
    try:
        payment = conn.execute("SELECT status FROM payments WHERE id=?", (payment_id,)).fetchone()
        assert payment["status"] == "refunded"
        review = conn.execute("SELECT hidden FROM reviews WHERE id=?", (review_id,)).fetchone()
        assert review["hidden"] == 1
        listing = conn.execute("SELECT status FROM properties WHERE id=?", (prop["id"],)).fetchone()
        assert listing["status"] == "unpublished"
        user = conn.execute("SELECT account_status FROM users WHERE id=?", (against["id"],)).fetchone()
        assert user["account_status"] == "suspended"
        notes = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id=? AND kind='dispute'",
            (opener["id"],),
        ).fetchone()[0]
        assert notes >= 1
    finally:
        conn.close()

    overview = client.get(ROOT + "/overview", headers=admin_headers).json()
    keys = [row["key"] for row in overview["needs_attention"]]
    assert "disputes_open" in keys
    badges = client.get("/api/v1/badges", headers=admin_headers).json()
    assert "disputes_open" in badges


def test_legacy_rental_reports_appear_in_disputes(client):
    admin_token, _ = _admin(client)
    landlord_token, landlord = _register(client, "landlord")
    incident_id = str(uuid.uuid4())
    conn = _db()
    try:
        conn.execute(
            """INSERT INTO rental_incidents (id, user_id, thread, fingerprint, source, reason, evidence, state, created)
               VALUES (?, ?, ?, ?, 'text', 'Shared a phone number', 'call me on 0800', 'pending', ?)""",
            (incident_id, landlord["id"], str(uuid.uuid4()), uuid.uuid4().hex, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()
    listed = client.get(ROOT + "/disputes", headers=_auth(admin_token), params={"type": "report"})
    assert listed.status_code == 200, listed.text
    ids = {item["id"] for item in listed.json()["items"]}
    assert incident_id in ids
    detail = client.get(f"{ROOT}/disputes/{incident_id}", headers=_auth(admin_token))
    assert detail.status_code == 200, detail.text
    assert detail.json()["legacy_source"] == "rental_incident"
    overview = client.get(ROOT + "/overview", headers=_auth(admin_token)).json()
    reports = next(row for row in overview["needs_attention"] if row["key"] == "reports_open")
    assert reports["href"] == "/admin/reports"
    assert reports["count"] >= 1
    disputes = next(row for row in overview["needs_attention"] if row["key"] == "disputes_open")
    assert disputes["count"] >= 1
    assert landlord_token


def test_imported_report_status_persists_after_refresh(client):
    admin_token, _ = _admin(client)
    landlord_token, landlord = _register(client, "landlord")
    incident_id = str(uuid.uuid4())
    _db_exec(
        """INSERT INTO rental_incidents (id, user_id, thread, fingerprint, source, reason, evidence, state, created)
           VALUES (?, ?, ?, ?, 'text', 'Possible contact number', 'Example evidence', 'pending', ?)""",
        (incident_id, landlord["id"], str(uuid.uuid4()), uuid.uuid4().hex, datetime.now(timezone.utc).isoformat()),
    )
    base = f"{ROOT}/disputes/{incident_id}"
    headers = _auth(admin_token)
    assert client.get(base, headers=headers).json()["status"] == "open"
    for status in ("investigating", "awaiting_response", "resolved"):
        response = client.post(base + "/status", headers=headers, json={"status": status})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == status
        assert client.get(base, headers=headers).json()["status"] == status
    listed = client.get(ROOT + "/disputes", headers=headers, params={"status": "resolved", "q": incident_id})
    assert any(row["id"] == incident_id for row in listed.json()["items"])
    assert client.get(f"/api/v1/disputes/{incident_id}", headers=_auth(landlord_token)).json()["status"] == "resolved"
    # Closing an admin case is not a rental-safety strike or an account ban.
    with _db() as conn:
        assert conn.execute("SELECT state FROM rental_incidents WHERE id=?", (incident_id,)).fetchone()[0] == "pending"


def test_imported_report_tracks_explicit_rental_safety_decision(client):
    admin_token, _ = _admin(client)
    _, landlord = _register(client, "landlord")
    incident_id = str(uuid.uuid4())
    _db_exec(
        """INSERT INTO rental_incidents (id, user_id, thread, fingerprint, source, reason, evidence, state, created)
           VALUES (?, ?, ?, ?, 'text', 'Possible contact number', 'Example evidence', 'pending', ?)""",
        (incident_id, landlord["id"], str(uuid.uuid4()), uuid.uuid4().hex, datetime.now(timezone.utc).isoformat()),
    )
    base = f"{ROOT}/disputes/{incident_id}"
    headers = _auth(admin_token)
    assert client.get(base, headers=headers).json()["status"] == "open"
    changed = client.post(
        f"{ROOT}/rental-safety/{landlord['id']}", headers=headers,
        json={"case_id": incident_id, "action": "dismiss", "reason": "False positive"},
    )
    assert changed.status_code == 200, changed.text
    detail = client.get(base, headers=headers).json()
    assert detail["status"] == "dismissed"
    assert detail["resolution"]["summary"] == "False positive"
    assert any("Rental safety decision: dismiss" in item["body"] for item in detail["timeline"])
    assert client.get(base, headers=headers).json()["status"] == "dismissed"

def test_chat_case_references_are_scoped_and_live(client):
    admin_token, _ = _admin(client)
    opener_token, opener = _register(client, "student")
    against_token, against = _register(client, "landlord")
    stranger_token, stranger = _register(client, "agent")
    def create(token, kind, party):
        response = client.post("/api/v1/disputes", headers=_auth(token), json={
            "type": kind, "category": "behaviour", "subject": "Private reporter subject",
            "description": "Private report evidence", "against_user_id": party["id"],
        })
        assert response.status_code == 200, response.text
        return response.json()["id"]
    report = create(opener_token, "report", against)
    dispute = create(opener_token, "dispute", against)
    unrelated = create(stranger_token, "report", opener)
    for case_id in (report, dispute):
        response = client.post(f"{ROOT}/disputes/{case_id}/message", headers=_auth(admin_token),
                               json={"body": "We are reviewing this case.", "to": "both"})
        assert response.status_code == 200, response.text
    def thread(token):
        return next(c["id"] for c in client.get("/api/v1/messages/conversations", headers=_auth(token)).json()
                    if c["context"] == "support")
    opener_thread = thread(opener_token)
    against_thread = thread(against_token)
    def messages(token, cid):
        response = client.get(f"/api/v1/messages/conversations/{cid}", headers=_auth(token))
        assert response.status_code == 200, response.text
        return response.json()
    cards = {m["case_reference"]["id"]: m["case_reference"] for m in messages(opener_token, opener_thread) if m["case_reference"]}
    assert cards[report]["type"] == "report"
    assert cards[dispute]["type"] == "dispute"
    assert cards[report]["subject"] == "Private reporter subject"
    assert set(cards[report]) == {"id", "source", "type", "subject", "status"}
    recipient_cards = {m["case_reference"]["id"]: m["case_reference"] for m in messages(against_token, against_thread) if m["case_reference"]}
    assert recipient_cards[report]["subject"] == "Behaviour"
    assert client.get(f"/api/v1/messages/conversations/{against_thread}/cases", headers=_auth(against_token)).status_code == 403
    picker = client.get(f"/api/v1/messages/conversations/{against_thread}/cases", headers=_auth(admin_token))
    assert picker.status_code == 200, picker.text
    assert {c["id"] for c in picker.json()} == {report, dispute}
    def send(token, cid, case_id):
        return client.post(f"/api/v1/messages/conversations/{cid}", headers=_auth(token),
                           json={"body": "Case follow-up", "case_source": "dispute", "case_id": case_id})
    assert send(admin_token, against_thread, unrelated).status_code == 404
    assert send(against_token, against_thread, report).status_code == 403
    sent = send(admin_token, against_thread, report)
    assert sent.status_code == 200, sent.text
    assert sent.json()["case_reference"]["id"] == report
    status = client.post(f"{ROOT}/disputes/{report}/status", headers=_auth(admin_token), json={"status": "resolved"})
    assert status.status_code == 200, status.text
    assert all(m["case_reference"]["status"] == "resolved" for m in messages(against_token, against_thread)
               if m["case_reference"] and m["case_reference"]["id"] == report)
    assert client.get(f"/api/v1/messages/conversations/{against_thread}", headers=_auth(stranger_token)).status_code == 403
