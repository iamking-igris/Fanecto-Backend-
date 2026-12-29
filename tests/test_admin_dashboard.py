"""Admin dashboard contract: overview, analytics, revenue, moderation, support."""

import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from test_frontend_contract import _auth, _db_exec, _register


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


def test_non_admin_forbidden_on_dashboard_routes(client):
    token, _user = _register(client, "student")
    headers = _auth(token)
    for path in (
        "/overview",
        "/analytics",
        "/revenue",
        "/admins",
        "/support",
    ):
        assert client.get(ROOT + path, headers=headers).status_code == 403
    other, target = _register(client, "landlord")
    assert client.get(f"{ROOT}/users/{target['id']}", headers=headers).status_code == 403
    assert client.patch(f"{ROOT}/users/{target['id']}", json={"display_name": "X"}, headers=headers).status_code == 403
    assert client.post(f"{ROOT}/users/{target['id']}/ban", json={"reason": "no"}, headers=headers).status_code == 403
    assert client.post(ROOT + "/admins", json={"email": "a@b.c", "password": "0123456789", "display_name": "A"}, headers=headers).status_code == 403
    assert other


def test_overview_analytics_revenue_shapes_and_math(client):
    admin_token, _admin_user = _admin(client)
    headers = _auth(admin_token)
    seeker_token, seeker = _register(client, "student", first="Ada", last="Okoro")
    landlord_token, landlord = _register(client, "landlord", first="Bola", last="Ade")
    before = client.get(ROOT + "/revenue", headers=headers, params={"range": "30d"}).json()["summary"]

    conn = _db()
    try:
        payment_id = str(uuid.uuid4())
        refund_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO payments (id, kind, payer_id, amount, currency, status, provider,
               idempotency_key, fanecto_fee, inspector_share, created_at, updated_at)
               VALUES (?, 'rental', ?, 150000, 'NGN', 'captured', 'paystack_test', ?, 7500, 0,
               CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (payment_id, seeker["id"], "idem-" + payment_id),
        )
        conn.execute(
            """INSERT INTO payments (id, kind, payer_id, amount, currency, status, provider,
               idempotency_key, fanecto_fee, inspector_share, created_at, updated_at)
               VALUES (?, 'inspection', ?, 25000, 'NGN', 'captured', 'mock', ?, 5000, 0,
               CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (str(uuid.uuid4()), seeker["id"], "idem-" + uuid.uuid4().hex),
        )
        conn.execute(
            """INSERT INTO refunds (id, payment_id, amount, status, created_at, updated_at)
               VALUES (?, ?, 20000, 'processed', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (refund_id, payment_id),
        )
        conn.commit()
    finally:
        conn.close()

    overview = client.get(ROOT + "/overview", headers=headers, params={"range": "30d"})
    assert overview.status_code == 200, overview.text
    body = overview.json()
    assert body["range"] == "30d"
    for key in ("users", "properties", "inspections", "transactions", "total_sales", "net_profit"):
        kpi = body["kpis"][key]
        assert set(kpi) >= {"value", "delta", "delta_pct", "spark"}
        assert isinstance(kpi["spark"], list)
    keys = [row["key"] for row in body["needs_attention"]]
    assert keys == [
        "identity_pending",
        "support_open",
        "refunds_pending",
        "payouts_awaiting",
        "disputes_open",
        "reports_open",
        "appeals_open",
    ]
    assert body["kpis"]["total_sales"]["value"] == before["total_sales"] + 175000
    # Partial refund of ₦20,000 on a ₦150,000 payment loses a proportional fee share.
    assert body["kpis"]["net_profit"]["value"] == before["net_profit"] + 11500
    assert any(item["kind"] == "signup" for item in body["recent_activity"])

    analytics = client.get(ROOT + "/analytics", headers=headers, params={"range": "7d"})
    assert analytics.status_code == 200, analytics.text
    data = analytics.json()
    assert data["buckets"] == "day"
    assert len(data["timeseries"]) == 7
    assert data["totals"]["users"] >= 3
    assert "student" in data["breakdowns"]["roles"]
    assert set(data["funnel"]) == {"signups", "verified", "inspections_booked", "rentals_paid"}

    for range_key, buckets, minimum in (("30d", "day", 30), ("90d", "week", 12), ("12m", "month", 12)):
        payload = client.get(ROOT + "/analytics", headers=headers, params={"range": range_key}).json()
        assert payload["buckets"] == buckets
        assert len(payload["timeseries"]) >= minimum or range_key == "90d"
        if range_key == "30d":
            assert len(payload["timeseries"]) == 30
        if range_key == "12m":
            assert len(payload["timeseries"]) == 12

    revenue = client.get(ROOT + "/revenue", headers=headers, params={"range": "30d", "include_test": True})
    assert revenue.status_code == 200, revenue.text
    rev = revenue.json()
    assert rev["currency"] == "NGN"
    assert rev["include_test"] is True
    assert rev["test_providers"] == ["mock", "paystack_test"]
    summary = rev["summary"]
    assert summary["total_sales"] == before["total_sales"] + 175000
    assert summary["platform_fees"] == before["platform_fees"] + 12500
    assert summary["refunds_total"] == before["refunds_total"] + 20000
    assert summary["refunded_fees"] == before["refunded_fees"] + 1000
    assert summary["net_profit"] == summary["platform_fees"] - summary["refunded_fees"]
    assert summary["transactions"] == before["transactions"] + 2
    assert summary["average_order_value"] == int(summary["total_sales"] / summary["transactions"])
    assert summary["take_rate_pct"] == round(summary["platform_fees"] / summary["total_sales"] * 100, 2)
    assert "previous" in rev and "timeseries" in rev
    assert rev["recent_transactions"]
    live_only = client.get(ROOT + "/revenue", headers=headers, params={"include_test": False}).json()
    assert live_only["include_test"] is False
    assert live_only["summary"]["total_sales"] <= summary["total_sales"]

    profile = client.get(f"{ROOT}/users/{seeker['id']}", headers=headers)
    assert profile.status_code == 200, profile.text
    card = profile.json()
    assert card["user"]["email"] == seeker["email"]
    assert card["user"]["account_status"] == "active"
    assert "stats" in card and "listings" in card
    assert landlord_token and landlord


def test_user_moderation_ban_blocks_login_and_guards(client):
    admin_token, admin = _admin(client)
    headers = _auth(admin_token)
    token, target = _register(client, "agent", first="Chi", last="Eze")

    patched = client.patch(
        f"{ROOT}/users/{target['id']}",
        headers=headers,
        json={"display_name": "Chioma Eze", "fanecto_verified": True},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["display_name"] == "Chioma Eze" or patched.json()["name"] == "Chioma Eze"

    suspended = client.post(
        f"{ROOT}/users/{target['id']}/suspend",
        headers=headers,
        json={"reason": "Chargeback review", "duration_hours": 24},
    )
    assert suspended.status_code == 200, suspended.text
    assert suspended.json()["account_status"] == "suspended"
    login = client.post("/api/v1/auth/login", json={"email": target["email"], "password": "secret123"})
    assert login.status_code == 403

    restored = client.post(f"{ROOT}/users/{target['id']}/restore", headers=headers, json={"reason": "Cleared"})
    assert restored.status_code == 200
    assert restored.json()["account_status"] == "active"

    banned = client.post(f"{ROOT}/users/{target['id']}/ban", headers=headers, json={"reason": "Fraud"})
    assert banned.status_code == 200, banned.text
    assert banned.json()["account_status"] == "banned"
    login = client.post("/api/v1/auth/login", json={"email": target["email"], "password": "secret123"})
    assert login.status_code == 403
    assert client.get("/api/v1/auth/me", headers=_auth(token)).status_code == 403
    assert client.post(
        "/api/v1/support/tickets",
        headers=_auth(token),
        json={"category": "general", "subject": "Need help", "description": "Please help me"},
    ).status_code == 403

    assert client.post(f"{ROOT}/users/{admin['id']}/ban", headers=headers, json={"reason": "self"}).status_code == 403
    assert client.post(f"{ROOT}/users/{admin['id']}/suspend", headers=headers, json={"reason": "self"}).status_code == 403
    assert client.delete(f"{ROOT}/users/{admin['id']}", headers=headers, params={"confirm": admin["email"]}).status_code == 403
    assert client.delete(f"{ROOT}/users/{target['id']}", headers=headers).status_code == 422
    assert client.delete(f"{ROOT}/users/{target['id']}", headers=headers, params={"confirm": "wrong@email.test"}).status_code == 422

    conn = _db()
    try:
        actions = [row[0] for row in conn.execute("SELECT action FROM audit_logs WHERE target=?", (target["id"],))]
    finally:
        conn.close()
    assert "user.suspend" in actions
    assert "user.ban" in actions
    assert "user.restore" in actions


def test_admin_accounts_create_duplicate_and_last_admin_guard(client):
    admin_token, admin = _admin(client)
    headers = _auth(admin_token)
    listed = client.get(ROOT + "/admins", headers=headers)
    assert listed.status_code == 200, listed.text
    assert any(row["is_self"] for row in listed.json())

    ops_email = f"ops-{uuid.uuid4().hex[:10]}@example.com"
    created = client.post(
        ROOT + "/admins",
        headers=headers,
        json={"email": ops_email, "password": "longenough1", "display_name": "Ops Admin"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["email"] == ops_email
    duplicate = client.post(
        ROOT + "/admins",
        headers=headers,
        json={"email": ops_email, "password": "longenough1", "display_name": "Ops Admin"},
    )
    assert duplicate.status_code == 409
    short = client.post(
        ROOT + "/admins",
        headers=headers,
        json={"email": f"short-{uuid.uuid4().hex[:8]}@example.com", "password": "short", "display_name": "Short"},
    )
    assert short.status_code == 422

    login = client.post("/api/v1/auth/login", json={"email": ops_email, "password": "longenough1"})
    assert login.status_code == 200, login.text
    assert login.json()["user"]["role"] == "admin"

    revoke_self = client.post(f"{ROOT}/admins/{admin['id']}/revoke", headers=headers)
    assert revoke_self.status_code == 403
    revoked = client.post(f"{ROOT}/admins/{created.json()['id']}/revoke", headers=headers)
    assert revoked.status_code == 200, revoked.text

    # Recreate a second admin, then ensure last-admin demotion is refused after revoking extras.
    second = client.post(
        ROOT + "/admins",
        headers=headers,
        json={"email": f"second-{uuid.uuid4().hex[:8]}@example.com", "password": "longenough1", "display_name": "Second"},
    )
    assert second.status_code == 200
    # Original admin cannot delete themselves.
    assert client.delete(f"{ROOT}/users/{admin['id']}", headers=headers, params={"confirm": admin["email"]}).status_code == 403
    # After revoking the extra admin, the remaining admin cannot be demoted.
    assert client.post(f"{ROOT}/admins/{second.json()['id']}/revoke", headers=headers).status_code == 200
    demote = client.patch(f"{ROOT}/users/{admin['id']}", headers=headers, json={"role": "seeker"})
    assert demote.status_code == 403


def test_support_reply_creates_conversation_and_user_can_respond(client):
    admin_token, admin = _admin(client)
    headers = _auth(admin_token)
    user_token, user = _register(client, "seeker", first="Ada", last="Okoro")
    ticket = client.post(
        "/api/v1/support/tickets",
        headers=_auth(user_token),
        json={"category": "billing", "subject": "Refund question", "description": "Where is my refund?"},
    )
    assert ticket.status_code == 200, ticket.text
    ticket_id = ticket.json()["id"]

    listed = client.get(ROOT + "/support", headers=headers, params={"status": "submitted", "q": "Refund"})
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] >= 1
    assert listed.json()["items"][0]["subject"]

    reply = client.post(
        f"{ROOT}/support/{ticket_id}/reply",
        headers=headers,
        json={"body": "We are checking this now.", "status": "reviewing"},
    )
    assert reply.status_code == 200, reply.text
    payload = reply.json()
    conversation_id = payload["conversation_id"]
    assert payload["ticket"]["status"] == "reviewing"
    assert payload["ticket"]["conversation_id"] == conversation_id
    assert payload["message"]["body"] == "We are checking this now."

    inbox = client.get("/api/v1/messages/conversations", headers=_auth(user_token))
    assert inbox.status_code == 200, inbox.text
    support = next(row for row in inbox.json() if row["id"] == conversation_id)
    assert support["context"] == "support"
    assert support["counterpart"]["display_name"] == "Fanecto Support"

    messages = client.get(f"/api/v1/messages/conversations/{conversation_id}", headers=_auth(user_token))
    assert messages.status_code == 200
    tagged = next(item for item in messages.json() if item["body"] == "We are checking this now.")
    assert tagged["case_reference"] == {"id": ticket_id, "source": "support", "type": "support", "subject": "Refund question", "status": "reviewing"}
    sent = client.post(
        f"/api/v1/messages/conversations/{conversation_id}",
        headers=_auth(user_token),
        json={"body": "Thank you, I will wait."},
    )
    assert sent.status_code == 200, sent.text

    admin_inbox = client.get("/api/v1/messages/conversations", headers=headers)
    assert any(row["id"] == conversation_id for row in admin_inbox.json())
    badges = client.get("/api/v1/notifications/summary", headers=headers)
    assert badges.status_code == 200
    assert badges.json()["unread_messages"] >= 1

    again = client.post(
        f"{ROOT}/users/{user['id']}/message",
        headers=headers,
        json={"body": "Following up on your ticket.", "support_ticket_id": ticket_id},
    )
    assert again.status_code == 200, again.text
    assert again.json()["conversation_id"] == conversation_id

    notices = client.get("/api/v1/notifications", headers=_auth(user_token))
    assert notices.status_code == 200
    assert any("Support" in item["title"] or item["kind"] == "support" for item in notices.json())
    assert admin


def test_hard_delete_nulls_financial_fks_and_removes_user(client):
    admin_token, _admin_user = _admin(client)
    headers = _auth(admin_token)
    landlord_token, landlord = _register(client, "landlord", first="Lara", last="Owner")
    seeker_token, seeker = _register(client, "student", first="Sam", last="Seeker")
    inspector_token, inspector = _register(client, "inspector", first="Ini", last="Spector")

    conn = _db()
    try:
        property_id = str(uuid.uuid4())
        inspection_id = str(uuid.uuid4())
        payment_id = str(uuid.uuid4())
        review_id = str(uuid.uuid4())
        ticket_id = str(uuid.uuid4())
        conversation_id = str(uuid.uuid4())
        message_id = str(uuid.uuid4())
        notification_id = str(uuid.uuid4())
        audit_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO properties (id, owner_user_id, title, property_type, status, state, area,
               rent_amount, rent_frequency, verification_status, total_units, available_units, created_at, updated_at)
               VALUES (?, ?, 'Yaba flat', 'apartment', 'published', 'Lagos', 'Yaba', 500000, 'annually',
               'unverified', 1, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (property_id, landlord["id"]),
        )
        conn.execute(
            """INSERT INTO inspections (id, property_id, seeker_id, inspector_id, status, fee_total, chat_unlocked,
               property_authorization_status, report_status, payout_status, reschedule_status, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'confirmed', 0, 0, 'not_required', 'not_submitted', 'not_applicable', 'none',
               CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (inspection_id, property_id, seeker["id"], inspector["id"]),
        )
        conn.execute(
            """INSERT INTO payments (id, kind, payer_id, amount, currency, status, provider, idempotency_key,
               property_id, fanecto_fee, inspector_share, created_at, updated_at)
               VALUES (?, 'rental', ?, 150000, 'NGN', 'captured', 'mock', ?, ?, 7500, 0,
               CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (payment_id, landlord["id"], "idem-" + payment_id, property_id),
        )
        conn.execute(
            """INSERT INTO reviews (id, author_id, target_user_id, target_role, rating, comment, hidden, created_at)
               VALUES (?, ?, ?, 'landlord', 5, 'Great', 0, CURRENT_TIMESTAMP)""",
            (review_id, seeker["id"], landlord["id"]),
        )
        conn.execute(
            """INSERT INTO support_tickets (id, user_id, category, subject, description, status, created_at, updated_at)
               VALUES (?, ?, 'general', 'Help', 'Need help please', 'submitted', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (ticket_id, landlord["id"]),
        )
        conn.execute(
            "INSERT INTO conversations (id, context, restricted, created_at) VALUES (?, 'rental', 0, CURRENT_TIMESTAMP)",
            (conversation_id,),
        )
        conn.execute(
            "INSERT INTO conversation_participants (id, conversation_id, user_id, created_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
            (str(uuid.uuid4()), conversation_id, landlord["id"]),
        )
        conn.execute(
            "INSERT INTO conversation_participants (id, conversation_id, user_id, created_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
            (str(uuid.uuid4()), conversation_id, seeker["id"]),
        )
        conn.execute(
            """INSERT INTO messages (id, conversation_id, sender_id, body, kind, created_at)
               VALUES (?, ?, ?, 'Hello', 'text', CURRENT_TIMESTAMP)""",
            (message_id, conversation_id, landlord["id"]),
        )
        conn.execute(
            """INSERT INTO notifications (id, user_id, title, body, kind, read, created_at)
               VALUES (?, ?, 'Hi', 'Body', 'general', 0, CURRENT_TIMESTAMP)""",
            (notification_id, landlord["id"]),
        )
        conn.execute(
            """INSERT INTO audit_logs (id, actor_id, action, target, reason, created_at)
               VALUES (?, ?, 'seed', ?, 'keep', CURRENT_TIMESTAMP)""",
            (audit_id, landlord["id"], landlord["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    deleted = client.delete(
        f"{ROOT}/users/{landlord['id']}",
        headers=headers,
        params={"confirm": landlord["email"]},
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    assert deleted.json()["id"] == landlord["id"]

    conn = _db()
    try:
        assert conn.execute("SELECT id FROM users WHERE id=?", (landlord["id"],)).fetchone() is None
        payment = conn.execute("SELECT payer_id, amount FROM payments WHERE id=?", (payment_id,)).fetchone()
        assert payment is not None
        assert payment["payer_id"] is None
        assert payment["amount"] == 150000
        audit = conn.execute("SELECT actor_id FROM audit_logs WHERE id=?", (audit_id,)).fetchone()
        assert audit is not None
        assert audit["actor_id"] is None
        assert conn.execute("SELECT id FROM notifications WHERE id=?", (notification_id,)).fetchone() is None
        assert conn.execute("SELECT id FROM properties WHERE id=?", (property_id,)).fetchone() is None
    finally:
        conn.close()
    assert seeker_token and inspector_token and landlord_token


def test_restricted_user_can_still_login(client):
    token, user = _register(client, "seeker")
    _db_exec("UPDATE users SET account_status='restricted' WHERE id=?", (user["id"],))
    login = client.post("/api/v1/auth/login", json={"email": user["email"], "password": "secret123"})
    assert login.status_code == 200, login.text
    me = client.get("/api/v1/auth/me", headers=_auth(token))
    assert me.status_code == 200
    assert me.json()["account_status"] == "restricted"


def test_alembic_upgrade_head_on_sqlite(tmp_path):
    import subprocess
    import sys

    db_path = tmp_path / "alembic_admin.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
    env["SESSION_SECRET"] = "test-secret-for-alembic-upgrade"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    conn = sqlite3.connect(db_path)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        assert "suspended_until" in cols
        assert "status_reason" in cols
        ticket_cols = {row[1] for row in conn.execute("PRAGMA table_info(support_tickets)")}
        assert "conversation_id" in ticket_cols
        payment_cols = {row[1]: row for row in conn.execute("PRAGMA table_info(payments)")}
        assert payment_cols["payer_id"][3] == 0  # nullable
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == "f7a8c1d2e390"
        message_cols = {row[1]: row for row in conn.execute("PRAGMA table_info(messages)")}
        assert message_cols["case_id"][3] == 0
        assert message_cols["case_source"][3] == 0
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "platform_settings" in tables
        assert "disputes" in tables
        assert "dispute_events" in tables
        assert "journey_guide_progress" in tables
        assert {"push_subscriptions", "push_jobs"} <= tables
    finally:
        conn.close()


def test_admin_can_unpublish_listing(client):
    admin_token, _admin_user = _admin(client)
    landlord_token, _landlord = _register(client, "landlord")
    from test_rental_chat import _create, _publish

    prop = _create(client, landlord_token)
    _publish(client, landlord_token, prop["id"])
    unpublished = client.post(f"/api/v1/properties/{prop['id']}/unpublish", headers=_auth(admin_token))
    assert unpublished.status_code == 200, unpublished.text
    assert unpublished.json()["status"] == "unpublished"
