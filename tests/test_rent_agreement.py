import hashlib
import hmac
import json
import sqlite3
from datetime import timedelta

from app.core.config import get_settings
from app.integrations.payments import rental_checkout
from app.services import rent_service
from rent_helpers import offer, decide
from test_property_units import _register, _headers, _create, _publish

BASE = "/api/v1/payments/rent-requests"


def setup(client):
    owner, _ = _register(client, "landlord")
    tenant, uid = _register(client, "student")
    pid = _create(client, owner)["id"]
    _publish(client, owner, pid)
    payload = dict(offer(client, tenant, pid), property_id=pid, to_user_id=uid,
                   annual_rent=250000, deposit=20000, notes="Return deposit at handover")
    return owner, tenant, payload


def send(client, owner, payload):
    return client.post(BASE, headers=_headers(owner), json=payload)


def pay(client, tenant, rid):
    return client.post(f"{BASE}/{rid}/pay", headers=_headers(tenant))


def requests(client, token):
    return client.get(BASE, headers=_headers(token)).json()


def test_private_fee_acceptance_and_renewal(client, monkeypatch):
    owner, tenant, data = setup(client)
    other, uid = _register(client, "student")
    assert send(client, owner, dict(data, to_user_id=uid)).status_code == 403
    assert send(client, owner, dict(data, fanecto_fee=1)).status_code == 422
    assert send(client, owner, dict(data, deposit=-1)).status_code == 422
    assert send(client, owner, dict(data, months=0)).status_code == 422
    sent = send(client, owner, data).json()
    rid = sent["id"]
    assert sent["fanecto_fee"] == 12500 and sent["net_rent"] == 250000
    assert sent["total_payable"] == 282500
    assert requests(client, other) == []
    assert requests(client, tenant)[0]["fanecto_fee"] == 12500
    assert "net_rent" not in requests(client, tenant)[0]
    assert pay(client, tenant, rid).status_code == 409
    assert decide(client, other, rid).status_code == 403
    assert decide(client, owner, rid).status_code == 403
    assert decide(client, tenant, rid).json()["accepted_at"]
    assert decide(client, owner, rid, "withdraw").status_code == 409
    assert send(client, owner, data).status_code == 409
    assert pay(client, tenant, rid).json()["amount"] == 282500
    assert pay(client, tenant, rid).status_code == 409
    history = client.get("/api/v1/payments/history", headers=_headers(tenant)).json()
    assert len(history) == 1 and history[0]["fanecto_fee"] == 12500
    receipt = requests(client, tenant)[0]
    assert receipt["payment_id"] == history[0]["id"] and receipt["test"]
    assert receipt["notes"] == data["notes"]
    expiry = rent_service.date.fromisoformat(receipt["period_end"])
    for count in (60, 30, 7):
        monkeypatch.setattr(rent_service, "today", lambda: expiry - timedelta(days=count))
        for _ in range(2):
            notifications = client.get("/api/v1/notifications", headers=_headers(tenant)).json()
        assert len([n for n in notifications if "expiring" in n["title"]]) == [60, 30, 7].index(count) + 1
    renewal = dict(data, period_start=expiry.isoformat(), renewal_of=rid, deposit=0, due_date=expiry.isoformat())
    new = send(client, owner, renewal).json()
    assert decide(client, tenant, new["id"]).status_code == 200
    assert pay(client, tenant, new["id"]).status_code == 200
    assert send(client, owner, renewal).status_code == 409
    assert client.get("/api/v1/properties/"+data["property_id"], headers=_headers(owner)).json()["available_units"] == 0


def test_hold_release_and_revision(client):
    owner, tenant, data = setup(client)
    pid = data["property_id"]
    other, uid = _register(client, "student")
    first = send(client, owner, data).json()["id"]
    second = send(client, owner, {**data, **offer(client, other, pid), "to_user_id": uid}).json()["id"]
    assert decide(client, tenant, first).status_code == 200
    assert decide(client, other, second).status_code == 409
    with sqlite3.connect("test_fanecto.db") as db:
        db.execute("UPDATE rent_payment_requests SET reserved_until='2020-02-02 00:00:00' WHERE id=?", (first,))
    assert decide(client, other, second).status_code == 200
    assert pay(client, tenant, first).status_code == 409
    assert decide(client, other, second, "decline").status_code == 200
    assert decide(client, owner, first, "withdraw").status_code == 200
    revised = send(client, owner, dict(data, annual_rent=240000)).json()
    assert revised["id"] != first and "accepted_at" not in revised
    assert pay(client, tenant, first).status_code == 409


def test_hosted_verification_webhook_and_replay(client, monkeypatch):
    from test_email_delivery import _enable, _rows
    _enable(monkeypatch)
    monkeypatch.setattr(get_settings(), "email_test_events", True)
    owner, tenant, data = setup(client)
    rid = send(client, owner, data).json()["id"]
    assert decide(client, tenant, rid).status_code == 200
    settings = get_settings()
    monkeypatch.setattr(settings, "rent_checkout", "paystack_test")
    monkeypatch.setattr(settings, "payment_secret_key", "sk_test_fixture")
    monkeypatch.setattr(settings, "payment_webhook_secret", "")
    response = {"status": "success", "domain": "test", "currency": "NGN", "amount": 1}

    async def provider(path, payload=None):
        if path == "initialize":
            assert payload["amount"] == 28250000
            response["reference"] = payload["reference"]
            return {"authorization_url": "https://checkout.paystack.com/test", "reference": response["reference"]}
        return response

    monkeypatch.setattr(rental_checkout, "_call", provider)
    assert pay(client, tenant, rid).json()["status"] == "pending"
    assert pay(client, tenant, rid).json()["status"] == "pending"
    ref = response["reference"]
    verify = f"/api/v1/payments/rent-checkout/{ref}/verify"
    assert client.post(verify, headers=_headers(tenant)).status_code == 409
    assert client.post(verify, headers=_headers(owner)).status_code == 403
    assert requests(client, tenant)[0]["status"] == "awaiting_payment"
    response["amount"] = 28250000
    body = json.dumps({"event": "charge.success", "data": {"reference": ref}}).encode()
    url = "/api/v1/payments/rent-webhook"
    assert client.post(url, content=body).status_code == 403
    signature = hmac.new(settings.payment_secret_key.encode(), body, hashlib.sha512).hexdigest()
    headers = {"x-paystack-signature": signature}
    assert client.post(url, content=body, headers=headers).json()["status"] == "captured"
    assert client.post(url, content=body, headers=headers).json()["status"] == "paid"
    assert client.post(verify, headers=_headers(tenant)).json()["status"] == "paid"
    assert len(client.get("/api/v1/payments/history", headers=_headers(tenant)).json()) == 1
    assert requests(client, owner)[0]["test"]
    assert _rows("select subject from email_jobs where user_id=? and category='payment'", (data["to_user_id"],)) == [("Test · Rent payment confirmed",)]


def test_custom_rental_periods(client):
    owner, tenant, data = setup(client)
    start = rent_service.date.fromisoformat(data["period_start"])
    end = start + timedelta(days=43)
    exact = {k: v for k, v in data.items() if k != "months"}
    assert send(client, owner, dict(data, months=121)).status_code == 422
    assert send(client, owner, dict(data, months=1.5)).status_code == 422
    assert send(client, owner, dict(exact, period_end=start.isoformat())).status_code == 422
    assert send(client, owner, dict(exact, period_end=(start-timedelta(days=1)).isoformat())).status_code == 422
    assert send(client, owner, exact).status_code == 422
    assert send(client, owner, dict(data, period_end=end.isoformat())).status_code == 422
    assert send(client, owner, dict(exact, period_end=(start+timedelta(days=4000)).isoformat())).status_code == 422

    # 1 year + 4 months is a regular calendar-month term.
    custom = send(client, owner, dict(data, months=16))
    assert custom.status_code == 200, custom.text
    assert custom.json()["months"] == 16
    assert custom.json()["period_end"] == (start + rent_service.relativedelta(months=16)).isoformat()
    assert decide(client, owner, custom.json()["id"], "withdraw").status_code == 200

    # Exact irregular terms retain their requested expiration date through payment.
    sent = send(client, owner, dict(exact, period_end=end.isoformat()))
    assert sent.status_code == 200, sent.text
    record = sent.json()
    rid = record["id"]
    assert record["months"] == 2
    assert record["period_end"] == end.isoformat()
    assert decide(client, tenant, rid).status_code == 200
    assert pay(client, tenant, rid).status_code == 200
    receipt = next(row for row in requests(client, tenant) if row["id"] == rid)
    assert receipt["status"] == "paid"
    assert receipt["period_end"] == end.isoformat()
    assert receipt["total_payable"] == record["total_payable"]
    renewal_end = end + timedelta(days=21)
    renewed = send(client, owner, dict(exact, period_start=end.isoformat(),
                                     period_end=renewal_end.isoformat(), renewal_of=rid))
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["months"] == 1
    assert renewed.json()["period_end"] == renewal_end.isoformat()
    assert decide(client, tenant, renewed.json()["id"]).status_code == 200
    assert pay(client, tenant, renewed.json()["id"]).status_code == 200

def test_production_does_not_enable_mock(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "environment", "production")
    for key in ("mock", "auto", "paystack_test", "disabled"):
        monkeypatch.setattr(s, "rent_checkout", key)
        assert rental_checkout.mode() == "disabled"


def test_late_checkout_requires_review_and_preserves_unit(client, monkeypatch):
    owner, tenant, data = setup(client)
    rid = send(client, owner, data).json()["id"]
    assert decide(client, tenant, rid).status_code == 200
    with sqlite3.connect("test_fanecto.db") as db:
        db.execute("UPDATE rent_payment_requests SET checkout_reference='rent-late', "
                   "reserved_until='2021-02-03 00:00:00' WHERE id=?", (rid,))

    async def verified(reference, amount):
        return True

    monkeypatch.setattr(rental_checkout, "verified", verified)
    path = "/api/v1/payments/rent-checkout/rent-late/verify"
    for _ in range(2):
        assert client.post(path, headers=_headers(tenant)).json()["status"] == "review_required"
    prop = client.get("/api/v1/properties/" + data["property_id"], headers=_headers(owner)).json()
    assert prop["available_units"] == 1
    assert len(client.get("/api/v1/payments/history", headers=_headers(tenant)).json()) == 1


def test_modern_signature_requires_current_timestamp(client, monkeypatch):
    import time
    settings = get_settings()
    monkeypatch.setattr(settings, "rent_checkout", "paystack_test")
    monkeypatch.setattr(settings, "payment_secret_key", "sk_test_fixture")
    monkeypatch.setattr(settings, "payment_webhook_secret", "whsec_example")
    url = "/api/v1/payments/rent-webhook"
    body = b'{"event":"other"}'
    for offset, expected in ((0, 200), (-700, 403)):
        t = str(int(time.time()) + offset)
        sig = hmac.new(b"whsec_example", t.encode()+b"."+body, hashlib.sha512).hexdigest()
        headers = {"Paystack-Signature": f"t={t},v1=whk_fixture:{sig}"}
        assert client.post(url, content=body, headers=headers).status_code == expected


def test_existing_provider_funded_request_keeps_original_total(client):
    owner, student, data = setup(client)
    rid = send(client, owner, data).json()["id"]
    with sqlite3.connect("test_fanecto.db") as db:
        db.execute("UPDATE rent_payment_requests SET total_payable=270000 WHERE id=?", (rid,))
    assert requests(client, owner)[0]["net_rent"] == 237500
    assert "fanecto_fee" not in requests(client, student)[0]
    assert decide(client, student, rid).status_code == 200
    assert pay(client, student, rid).json()["amount"] == 270000
    assert "fanecto_fee" not in client.get("/api/v1/payments/history", headers=_headers(student)).json()[0]
