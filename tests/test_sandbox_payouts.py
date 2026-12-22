import asyncio
import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.api.v1.endpoints import payouts as p
from app.core.security import hash_password


def test_sandbox_guards(monkeypatch):
    s = p.get_settings()
    monkeypatch.setattr(s, "payout_test_enabled", True)
    monkeypatch.setattr(s, "payment_secret_key", "sk_live_not_a_key")
    with pytest.raises(HTTPException):
        p.key()
    monkeypatch.setattr(s, "payment_secret_key", "sk_test_fixture")
    monkeypatch.setattr(s, "environment", "production")
    with pytest.raises(HTTPException):
        p.key()


def test_sandbox_flow(monkeypatch):
    asyncio.run(flow(monkeypatch))


async def flow(monkeypatch):
    settings = p.get_settings()
    monkeypatch.setattr(settings, "payout_test_enabled", True)
    monkeypatch.setattr(settings, "payment_secret_key", "sk_test_fixture")
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(p, "_directory", {})
    calls = []

    async def gateway(path, payload=None, params=None):
        if path == "bank":
            return {"data":[dict(active=True, code="057", name="Zenith")]}
        if path == "bank/resolve":
            return {"data":dict(account_name="Example", account_number=params["account_number"])}
        if path == "transferrecipient":
            return {"data":dict(domain="test", active=True, recipient_code="RCP_example", details=payload)}
        if path == "transfer":
            calls.append(payload)
            return {"data":dict(status="pending")}
        assert path == "transfer/verify/" + calls[-1]["reference"]
        return {"data":dict(**calls[-1], domain="test", status="success")}

    monkeypatch.setattr(p, "pay", gateway)
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(p.Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        users = [p.User(id=role, role=role, email=role+"@example.org", display_name="Example",
                        password_hash=hash_password("test-password")) for role in ["agent","inspector","landlord","student","admin"]]
        db.add_all(users)
        await db.flush()
        agent, inspector, owner, student, admin = users
        with pytest.raises(HTTPException):
            p.provider(student)
        with pytest.raises(HTTPException):
            p.admin(agent)
        versions = []
        for user in (owner, agent, inspector):
            details = dict(bank="057", number="1000000001")
            proof = (await p.resolve(p.Details(**details), user))["proof"]
            confirm = p.Confirm(**details, proof=proof, password="test-password", consent=True)
            with pytest.raises(HTTPException):
                await p.save(confirm.model_copy(update={"number":"1000000002"}), user, db)
            account = await p.save(confirm, user, db)
            assert "1000000001" not in str(account)
            versions.append(account["version"])
        payment = p.Payment(id="rent", kind="rental", amount=115000, fanecto_fee=5000,
                            rental_owner_id=owner.id, rental_agent_id=agent.id, payer_id=student.id,
                            provider="paystack_test", status="captured", idempotency_key="example")
        db.add(payment)
        db.add(p.RentPaymentRequest(payment_id="rent", property_id="home", annual_rent=100000,
            deposit=10000, fanecto_fee=5000, total_payable=115000, status="paid", accepted_at=p.now(),
            from_user_id=owner.id, to_user_id=student.id, period_start="start", period_end="end", due_date="due"))
        await db.flush()
        approval = p.Approval(versions=versions[:2], reviewed=True, commission=10000)
        with pytest.raises(HTTPException):
            await p.approve("rent", approval.model_copy(update={"versions":[]}), admin, db)
        payment.management_commission = 10000
        with pytest.raises(HTTPException):
            await p.approve("rent", approval.model_copy(update={"commission":9000}), admin, db)
        await p.approve("rent", approval, admin, db)
        with pytest.raises(HTTPException):
            await p.approve("rent", approval, admin, db)
        row = (await p.mine(owner, db))["history"][0]
        assert row["amount"] == 90000
        assert (await p.mine(agent, db))["history"][0]["amount"] == 10000
        ref = row["reference"]
        await p.send(ref, admin, db)
        with pytest.raises(HTTPException):
            await p.send(ref, admin, db)
        assert len(calls) == 1 and calls[0]["amount"] == 9000000
        assert (await p.verify(ref, admin, db))["status"] == "success"
        payment.provider = "paystack"
        assert not await p.eligible(db, payment)
        db.add(p.Inspection(id="job", property_id="home", seeker_id=student.id, inspector_id=inspector.id,
                            status="report_ready", report_status="ready", payout_status="eligible"))
        db.add(p.InspectionQuote(inspection_id="job", inspection_fee=5000, total_payable=5000,
                                 fanecto_share=1000, inspector_share=4000, scheduled_at=p.now(),
                                 payment_id="inspection", status="paid"))
        inspection = p.Payment(id="inspection", kind="inspection", amount=5000, fanecto_fee=1000,
                               inspector_share=4000, inspection_id="job", payer_id=student.id,
                               provider="mock", status="captured", idempotency_key="example2")
        db.add(inspection)
        await db.flush()
        assert (await p.eligible(db, inspection))["amount"] == 4000
        db.add(p.Refund(payment_id=inspection.id, amount=5000, status="initiated"))
        await db.flush()
        assert not await p.eligible(db, inspection)
    await engine.dispose()
