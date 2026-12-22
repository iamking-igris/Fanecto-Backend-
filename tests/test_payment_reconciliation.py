from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models
from app.database.base import Base
from app.integrations.payments import rental_checkout as checkout
from app.models.payment import LedgerEntry, Payment
from app.models.inspection import Inspection, InspectionQuote
from app.models.platform import RentPaymentRequest as Rent
from app.models.property import Property
from app.models.roommate import RoommateListing, RoommateConnection
from app.models.user import User
from app.services import hosted_collection, rent_service
from app.services.payment_reconciliation import pending_refs, reconcile_pending


def test_hosted_callback_never_uses_localhost(monkeypatch):
    s = SimpleNamespace(environment="staging", database_url="postgresql://example/db",
                        frontend_url="http://localhost:8080", rent_checkout="paystack_test",
                        payment_secret_key="sk_test_fixture", is_production=False)
    monkeypatch.setattr(checkout, "get_settings", lambda: s)
    assert checkout.return_url() == "https://fanecto.vercel.app/payments"
    assert checkout.include_test_history()
    s.frontend_url = "https://app.fanecto.ng/"
    assert checkout.return_url() == "https://app.fanecto.ng/payments"
    s.frontend_url = "https://127.0.0.1"
    assert checkout.return_url() == "https://fanecto.vercel.app/payments"
    s.environment, s.database_url, s.frontend_url = "development", "sqlite+aiosqlite://", "http://localhost:5173"
    assert checkout.return_url() == "http://localhost:5173/payments"
    s.environment, s.is_production, s.rent_checkout = "production", True, "paystack_live"
    s.payment_secret_key, s.frontend_url = "sk_live_fixture", "https://fanecto.vercel.app"
    assert not checkout.include_test_history()


@pytest.mark.asyncio
async def test_worker_recovers_rent_inspection_and_roommate_without_browser(monkeypatch, tmp_path):
    monkeypatch.setattr(checkout, "mode", lambda: "paystack_test")
    successes = set()

    async def init(reference, amount, email):
        return "https://checkout.paystack.com/" + reference

    async def verify(reference, amount):
        return reference in successes

    monkeypatch.setattr(checkout, "initialize", init)
    monkeypatch.setattr(checkout, "verified", verify)
    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "reconcile.db"))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as db:
            student = User(id="student", role="student", email="student@example.org", display_name="Student")
            landlord = User(id="landlord", role="landlord", email="owner@example.org", display_name="Owner")
            owner = User(id="owner", role="student", email="room@example.org", display_name="Room owner")
            prop = Property(id="home", owner_user_id=landlord.id, title="Home", status="published",
                            rent_amount=100000, property_type="apartment", state="Lagos", address_line="Lagos", city="Lagos", area="Lagos",
                            total_units=1, available_units=1)
            listing = RoommateListing(id="room", creator_id=owner.id, title="Room", location="Lagos", contribution_ngn=100000)
            now = datetime.now(timezone.utc)
            inspector = User(id="inspector", role="inspector", email="inspector@example.org", display_name="Inspector")
            job = Inspection(id="job", property_id=prop.id, seeker_id=student.id, inspector_id=inspector.id,
                             status="payment_pending")
            quote = InspectionQuote(id="quote", inspection_id=job.id, version=1, inspection_fee=5000,
                                    total_payable=5000, fanecto_share=1000, inspector_share=4000,
                                    status="accepted", scheduled_at=now)
            req = Rent(id="rental", property_id=prop.id, from_user_id=landlord.id, to_user_id=student.id,
                       annual_rent=100000, fanecto_fee=5000, total_payable=105000,
                       period_start=rent_service.today().isoformat(), period_end="2028-01-01",
                       due_date=rent_service.today().isoformat(), months=12, status="awaiting_payment",
                       accepted_at=now, reserved_until=now+timedelta(minutes=15))
            db.add_all([student, landlord, owner, prop, listing, req, inspector, job, quote])
            await db.commit()
            await rent_service.pay_rent_request(db, user=student, request_id=req.id)
            rent_ref = req.checkout_reference
            await db.commit()
            from app.services.roommate_service import request_connection, decide_connection
            connection = await request_connection(db, student, listing.id)
            await decide_connection(db, user=owner, connection_id=connection.id, accept=True)
            connection, payment = await hosted_collection.roommate_checkout(db, student, connection.id)
            room_ref, connection_id = payment["reference"], connection.id
            await db.commit()
            inspection_payment = await hosted_collection.inspection_checkout(db, student, quote.id)
            inspection_ref = inspection_payment["reference"]
            await db.commit()
        # No callback, endpoint call, or user click needed.
        await reconcile_pending(factory, "paystack_test")
        async with factory() as db:
            assert (await db.get(Rent, "rental")).status == "awaiting_payment"
            assert not (await db.get(RoommateConnection, connection_id)).paid
            assert (await db.get(Inspection, "job")).paid_at is None
        successes.add(rent_ref)
        await reconcile_pending(factory, "paystack_test")
        successes.add(room_ref)
        await reconcile_pending(factory, "paystack_test")
        successes.add(inspection_ref)
        await reconcile_pending(factory, "paystack_test")
        await reconcile_pending(factory, "paystack_test")
        async with factory() as db:
            assert (await db.get(Rent, "rental")).status == "paid"
            assert (await db.get(Property, "home")).available_units == 0
            c = await db.get(RoommateConnection, connection_id)
            assert c.paid and c.status == "accepted" and c.chat_unlocked
            job = await db.get(Inspection, "job")
            assert job.paid_at and job.chat_unlocked and job.status == "awaiting_property_authorization"
            inspection_pay = await db.scalar(select(Payment).where(Payment.kind == "inspection"))
            assert inspection_pay.amount == 5000
            assert inspection_pay.fanecto_fee == 1000
            assert inspection_pay.inspector_share == 4000
            assert job.fee_total == 5000
            assert await db.scalar(select(func.count()).select_from(Payment)) == 3
            assert await db.scalar(select(func.count()).select_from(LedgerEntry)) == 3
            assert await pending_refs(db, "paystack_test") == ([], [])
    finally:
        await engine.dispose()
