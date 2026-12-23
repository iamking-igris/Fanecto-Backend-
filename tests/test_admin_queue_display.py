"""Admin queues expose human-readable titles and resolved related records."""

import uuid

from app.api.v1.endpoints.admin import RESOURCES
from test_frontend_contract import _auth, _db_exec, _register

ROOT = "/api/v1/admin/operations/"
USER_CARD_KEYS = {"id", "name", "email", "role", "avatar_url"}
PROPERTY_CARD_KEYS = {"id", "title", "area", "location", "status"}


def _id() -> str:
    return str(uuid.uuid4())


def _queue(client, headers, kind, q=None):
    params = {"q": q} if q else None
    response = client.get(ROOT + kind, headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _item(payload, row_id):
    for item in payload["items"]:
        if item["id"] == row_id:
            return item
    raise AssertionError(f"{row_id} missing from queue: {[row['id'] for row in payload['items']]}")


def _assert_user_card(card, user, name):
    assert card is not None
    assert USER_CARD_KEYS <= set(card)
    assert card["id"] == user["id"]
    assert card["name"] == name
    assert card["email"] == user["email"]
    assert card["role"] == user["role"]
    assert card["name"] != user["id"]


def _seed(client):
    admin_token, admin = _register(client, "seeker", first="Queue", last="Admin")
    _, landlord = _register(client, "landlord", first="Musa", last="Keita")
    _, agent = _register(client, "agent", first="Tolu", last="Adebayo")
    _, inspector = _register(client, "inspector", first="Chioma", last="Eze")
    seeker_token, seeker = _register(client, "seeker", first="Ada", last="Okoro")
    _db_exec("UPDATE users SET role='admin' WHERE id=?", (admin["id"],))
    _db_exec(
        "UPDATE users SET verification_status='pending', account_status='suspended' WHERE id=?",
        (landlord["id"],),
    )
    headers = _auth(admin_token)

    property_id = _id()
    inspection_id = _id()
    quote_id = _id()
    agreement_id = _id()
    listing_id = _id()
    connection_id = _id()
    payment_id = _id()
    rent_id = _id()
    refund_id = _id()
    payout_id = _id()
    review_id = _id()
    conversation_id = _id()
    stamp = "2026-06-01 12:00:00"

    _db_exec(
        """
        INSERT INTO properties (
            id, owner_user_id, title, property_type, status, state, city, area,
            rent_amount, rent_frequency, verification_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            property_id, landlord["id"], "Lekki Garden Flat", "flat", "published",
            "Lagos", "Lagos", "Lekki", 150000, "annually", "unverified", stamp, stamp,
        ),
    )
    _db_exec(
        """
        INSERT INTO inspections (
            id, property_id, seeker_id, inspector_id, status, fee_total, scheduled_at,
            chat_unlocked, property_authorization_status, report_status, payout_status,
            reschedule_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            inspection_id, property_id, seeker["id"], inspector["id"], "scheduled", 25000,
            stamp, 0, "not_required", "not_submitted", "not_applicable", "none", stamp, stamp,
        ),
    )
    _db_exec(
        """
        INSERT INTO inspection_quotes (
            id, inspection_id, version, inspection_fee, transport_fee, other_fee,
            total_payable, fanecto_share, inspector_share, scheduled_at, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (quote_id, inspection_id, 1, 20000, 5000, 0, 25000, 5000, 20000, stamp, "paid", stamp),
    )
    _db_exec(
        """
        INSERT INTO agent_agreements (
            id, landlord_id, agent_id, property_id, status, commission_value, version,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (agreement_id, landlord["id"], agent["id"], property_id, "active", 10, 1, stamp, stamp),
    )
    _db_exec(
        """
        INSERT INTO roommate_listings (
            id, creator_id, title, location, contribution_ngn, roommates_wanted, status,
            availability_confirmed_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (listing_id, seeker["id"], "Yaba shared room", "Yaba", 80000, 1, "active", stamp, stamp, stamp),
    )
    _db_exec(
        """
        INSERT INTO roommate_connections (
            id, listing_id, seeker_id, creator_id, status, paid, chat_unlocked, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (connection_id, listing_id, inspector["id"], seeker["id"], "pending", 0, 0, stamp, stamp),
    )
    _db_exec(
        """
        INSERT INTO payments (
            id, kind, payer_id, amount, currency, status, provider, idempotency_key,
            property_id, fanecto_fee, inspector_share, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            payment_id, "rental", seeker["id"], 150000, "NGN", "captured", "mock",
            f"pay-{payment_id}", property_id, 7500, 0, stamp, stamp,
        ),
    )
    _db_exec(
        """
        INSERT INTO rent_payment_requests (
            id, property_id, from_user_id, to_user_id, annual_rent, fanecto_fee, total_payable,
            period_start, period_end, due_date, status, property_title, tenant_name,
            provider_name, deposit, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rent_id, property_id, landlord["id"], seeker["id"], 150000, 7500, 157500,
            "2026-07-01", "2027-06-30", "2026-07-01", "awaiting_acceptance",
            "Lekki Garden Flat", "Ada Okoro", "Musa Keita", 0, stamp,
        ),
    )
    _db_exec(
        """
        INSERT INTO refunds (
            id, payment_id, amount, status, reason, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (refund_id, payment_id, 150000, "initiated", "test refund", stamp, stamp),
    )
    _db_exec(
        """
        INSERT INTO payout_accounts (
            id, user_id, bank_name, account_number, account_name, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (payout_id, landlord["id"], "GTBank", "0123456789", "Musa Keita", "pending_review", stamp, stamp),
    )
    _db_exec(
        """
        INSERT INTO reviews (
            id, author_id, target_user_id, target_role, work_id, inspection_id,
            rating, comment, hidden, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            review_id, seeker["id"], landlord["id"], "landlord", payment_id, None,
            5, "Clear communication", 0, stamp,
        ),
    )
    _db_exec(
        """
        INSERT INTO conversations (id, context, property_id, inspection_id, restricted, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (conversation_id, "inspection", property_id, inspection_id, 0, stamp),
    )
    _db_exec(
        "INSERT INTO conversation_participants (id, conversation_id, user_id, created_at) VALUES (?, ?, ?, ?)",
        (_id(), conversation_id, seeker["id"], stamp),
    )
    _db_exec(
        "INSERT INTO conversation_participants (id, conversation_id, user_id, created_at) VALUES (?, ?, ?, ?)",
        (_id(), conversation_id, inspector["id"], stamp),
    )
    ticket = client.post(
        "/api/v1/support/tickets",
        headers=_auth(seeker_token),
        json={"category": "general", "subject": "Lease question", "description": "Need help"},
    )
    assert ticket.status_code in (200, 201), ticket.text
    announce = client.post(
        "/api/v1/admin/announcements",
        headers=headers,
        json={"title": "Queue notice", "message": "Test only", "audience": "seeker", "confirmed": True},
    )
    assert announce.status_code == 200, announce.text
    audit_id = _id()
    _db_exec(
        """
        INSERT INTO audit_logs (id, actor_id, action, target, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (audit_id, admin["id"], "user.status.suspended", landlord["id"], "review", stamp),
    )

    return {
        "headers": headers,
        "admin": admin,
        "landlord": landlord,
        "agent": agent,
        "inspector": inspector,
        "seeker": seeker,
        "ids": {
            "people": landlord["id"],
            "users": landlord["id"],
            "identity": landlord["id"],
            "badges": landlord["id"],
            "agents": agent["id"],
            "admins": admin["id"],
            "suspended": landlord["id"],
            "communications": conversation_id,
            "listings": property_id,
            "inspections": inspection_id,
            "quotes": quote_id,
            "agreements": agreement_id,
            "rooms": listing_id,
            "connections": connection_id,
            "payments": payment_id,
            "rent": rent_id,
            "refunds": refund_id,
            "payouts": payout_id,
            "reviews": review_id,
            "support": ticket.json()["id"],
            "audit": audit_id,
        },
    }


def test_every_queue_keeps_existing_keys_and_adds_labels(client):
    ctx = _seed(client)
    headers = ctx["headers"]
    for kind, (_model, field_list) in RESOURCES.items():
        fields = field_list.split()
        row_id = ctx["ids"].get(kind)
        payload = _queue(client, headers, kind, q=row_id or "Queue")
        assert "total" in payload and "items" in payload
        assert payload["items"], f"{kind} queue was empty"
        item = _item(payload, row_id) if row_id else payload["items"][0]
        assert set(item) >= {"id", "date", "actions", "fields", "title", "subtitle", "display"}
        assert item["title"]
        assert isinstance(item["display"], dict)
        for field in fields:
            assert field in item["fields"], f"{kind} lost field {field}"
        if kind == "identity":
            assert "document_on_file" in item["fields"]
        if kind == "people":
            assert "email" not in item["fields"]


def test_resolved_names_replace_raw_ids_in_titles(client):
    ctx = _seed(client)
    headers = ctx["headers"]
    ids = ctx["ids"]

    review = _item(_queue(client, headers, "reviews", q=ids["reviews"]), ids["reviews"])
    assert review["title"] == "Ada O. → Musa K. (Landlord)"
    assert review["subtitle"] == "Lekki Garden Flat"
    _assert_user_card(review["display"]["author"], ctx["seeker"], "Ada Okoro")
    _assert_user_card(review["display"]["target"], ctx["landlord"], "Musa Keita")
    assert PROPERTY_CARD_KEYS <= set(review["display"]["property"])
    assert review["display"]["property"]["title"] == "Lekki Garden Flat"
    assert review["display"]["rating"] == 5
    assert review["display"]["comment"] == "Clear communication"
    assert review["display"]["hidden"] in (False, 0)
    assert review["fields"]["target_user_id"] == ctx["landlord"]["id"]

    payment = _item(_queue(client, headers, "payments", q=ids["payments"]), ids["payments"])
    assert payment["title"] == "₦150,000 rent from Ada O."
    assert payment["subtitle"] == "Lekki Garden Flat"
    _assert_user_card(payment["display"]["payer"], ctx["seeker"], "Ada Okoro")
    assert payment["display"]["property"]["title"] == "Lekki Garden Flat"
    assert payment["display"]["payment"]["amount"] == 150000
    assert payment["fields"]["payer_id"] == ctx["seeker"]["id"]

    inspection = _item(_queue(client, headers, "inspections", q=ids["inspections"]), ids["inspections"])
    assert inspection["title"] == "Lekki Garden Flat"
    assert "Chioma Eze" in inspection["subtitle"]
    _assert_user_card(inspection["display"]["inspector"], ctx["inspector"], "Chioma Eze")
    assert inspection["display"]["inspection"]["property_title"] == "Lekki Garden Flat"
    assert inspection["fields"]["property_id"] == ids["listings"]

    agreement = _item(_queue(client, headers, "agreements", q=ids["agreements"]), ids["agreements"])
    assert agreement["title"] == "Landlord Musa K. × Agent Tolu A."
    assert agreement["subtitle"] == "Lekki Garden Flat"
    _assert_user_card(agreement["display"]["landlord"], ctx["landlord"], "Musa Keita")
    _assert_user_card(agreement["display"]["agent"], ctx["agent"], "Tolu Adebayo")

    listing = _item(_queue(client, headers, "listings", q=ids["listings"]), ids["listings"])
    assert listing["title"] == "Lekki Garden Flat"
    assert listing["subtitle"] == "Musa Keita"
    _assert_user_card(listing["display"]["owner"], ctx["landlord"], "Musa Keita")

    refund = _item(_queue(client, headers, "refunds", q=ids["refunds"]), ids["refunds"])
    assert refund["title"] == "₦150,000 refund to Ada O."
    _assert_user_card(refund["display"]["payer"], ctx["seeker"], "Ada Okoro")
    assert refund["display"]["payment"]["id"] == ids["payments"]

    payout = _item(_queue(client, headers, "payouts", q=ids["payouts"]), ids["payouts"])
    assert payout["title"] == "Musa Keita"
    _assert_user_card(payout["display"]["user"], ctx["landlord"], "Musa Keita")

    support = _item(_queue(client, headers, "support", q=ids["support"]), ids["support"])
    assert support["title"] == "Lease question"
    assert support["subtitle"] == "Ada Okoro"
    _assert_user_card(support["display"]["user"], ctx["seeker"], "Ada Okoro")

    audit = _item(_queue(client, headers, "audit", q=ids["audit"]), ids["audit"])
    assert audit["title"] == "Queue Admin · user.status.suspended"
    assert "Musa Keita" in audit["subtitle"]
    _assert_user_card(audit["display"]["actor"], {**ctx["admin"], "role": "admin"}, "Queue Admin")
    assert audit["display"]["target"]["kind"] == "user"
    assert audit["display"]["target"]["user"]["name"] == "Musa Keita"
    assert audit["fields"]["actor_id"] == ctx["admin"]["id"]
    assert audit["fields"]["target"] == ctx["landlord"]["id"]

    chat = _item(_queue(client, headers, "communications", q=ids["communications"]), ids["communications"])
    assert chat["title"] == "Lekki Garden Flat"
    assert "Ada Okoro" in chat["subtitle"] and "Chioma Eze" in chat["subtitle"]
    names = {person["name"] for person in chat["display"]["participants"]}
    assert names == {"Ada Okoro", "Chioma Eze"}

    rooms = _item(_queue(client, headers, "rooms", q=ids["rooms"]), ids["rooms"])
    assert rooms["title"] == "Yaba shared room"
    assert "Ada Okoro" in rooms["subtitle"]

    connection = _item(_queue(client, headers, "connections", q=ids["connections"]), ids["connections"])
    assert connection["title"] == "Yaba shared room"
    _assert_user_card(connection["display"]["seeker"], ctx["inspector"], "Chioma Eze")

    rent = _item(_queue(client, headers, "rent", q=ids["rent"]), ids["rent"])
    assert "Lekki Garden Flat" in rent["title"]
    assert "Ada Okoro" in rent["subtitle"]

    quotes = _item(_queue(client, headers, "quotes", q=ids["quotes"]), ids["quotes"])
    assert "Lekki Garden Flat" in quotes["title"]
    assert quotes["display"]["inspection"]["id"] == ids["inspections"]

    person = _item(_queue(client, headers, "users", q=ids["users"]), ids["users"])
    assert person["title"] == "Musa Keita"
    assert ctx["landlord"]["email"] in person["subtitle"]
    _assert_user_card(person["display"]["user"], ctx["landlord"], "Musa Keita")


def test_search_matches_resolved_names_emails_and_titles(client):
    ctx = _seed(client)
    headers = ctx["headers"]
    ids = ctx["ids"]

    payments = _queue(client, headers, "payments", q="Ada Okoro")
    assert any(row["id"] == ids["payments"] for row in payments["items"])
    payments_email = _queue(client, headers, "payments", q=ctx["seeker"]["email"])
    assert any(row["id"] == ids["payments"] for row in payments_email["items"])
    payments_title = _queue(client, headers, "payments", q="Lekki Garden")
    assert any(row["id"] == ids["payments"] for row in payments_title["items"])
    payments_id = _queue(client, headers, "payments", q=ids["payments"])
    assert any(row["id"] == ids["payments"] for row in payments_id["items"])

    listings = _queue(client, headers, "listings", q="Musa Keita")
    assert any(row["id"] == ids["listings"] for row in listings["items"])

    reviews = _queue(client, headers, "reviews", q="Ada Okoro")
    assert any(row["id"] == ids["reviews"] for row in reviews["items"])

    inspections = _queue(client, headers, "inspections", q="Chioma Eze")
    assert any(row["id"] == ids["inspections"] for row in inspections["items"])

    people = _queue(client, headers, "people", q=ctx["landlord"]["email"])
    assert any(row["id"] == ids["people"] for row in people["items"])

    audit = _queue(client, headers, "audit", q="Musa Keita")
    assert any(row["id"] == ids["audit"] for row in audit["items"])


def test_audit_logs_endpoint_adds_resolved_actor_and_target(client):
    ctx = _seed(client)
    logs = client.get("/api/v1/admin/audit-logs", headers=ctx["headers"])
    assert logs.status_code == 200, logs.text
    row = next(item for item in logs.json() if item["id"] == ctx["ids"]["audit"])
    assert row["actor_id"] == ctx["admin"]["id"]
    assert row["target"] == ctx["landlord"]["id"]
    assert row["action"] == "user.status.suspended"
    assert row["title"] == "Queue Admin · user.status.suspended"
    assert row["display"]["actor"]["name"] == "Queue Admin"
    assert row["display"]["target"]["label"].startswith("Musa Keita")
