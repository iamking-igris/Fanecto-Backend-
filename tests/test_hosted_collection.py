from datetime import datetime, timezone
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import pytest
import app.models
from app.core.exceptions import ConflictError, NotFoundError
from app.database.base import Base
from app.models.inspection import Inspection, InspectionQuote
from app.models.messaging import Conversation
from app.models.payment import LedgerEntry, Payment, Refund
from app.models.email import EmailJob
from app.models.roommate import RoommateConnection, RoommateListing
from app.models.user import User
from app.services import hosted_collection as h
from app.services.roommate_service import decide_connection, request_connection


@pytest.mark.asyncio
async def test_hosted_collection_is_idempotent_and_unlocks_only_after_verified(monkeypatch):
    from test_email_delivery import _enable
    from app.core.config import get_settings
    _enable(monkeypatch)
    monkeypatch.setattr(get_settings(), "email_test_events", True)
    monkeypatch.setattr(h.checkout, "mode", lambda: "paystack_test")
    initialized = []
    verified = set()

    async def initialize(ref, amount, email):
        initialized.append((ref, amount))
        return "https://checkout.paystack.com/" + ref

    async def verify(ref, amount):
        return ref in verified

    monkeypatch.setattr(h.checkout, "initialize", initialize)
    monkeypatch.setattr(h.checkout, "verified", verify)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            student = User(id="student", role="student", email="student@example.org", display_name="Student")
            owner = User(id="owner", role="student", email="owner@example.org", display_name="Owner")
            inspector = User(id="inspector", role="inspector", email="inspector@example.org", display_name="Inspector")
            job = Inspection(id="job", property_id="property", seeker_id=student.id,
                             inspector_id=inspector.id, status="payment_pending")
            quote = InspectionQuote(id="quote", inspection_id=job.id, version=1, inspection_fee=5000,
                    total_payable=5000, fanecto_share=1000, inspector_share=4000, status="accepted",
                    scheduled_at=datetime.now(timezone.utc))
            listing = RoommateListing(id="room", creator_id=owner.id, title="Room", location="Lagos",
                                      contribution_ngn=100000, roommates_wanted=1)
            db.add_all([student, owner, inspector, job, quote, listing])
            await db.commit()
            init = await h.inspection_checkout(db, student, quote.id)
            assert init["status"] == "pending" and not job.chat_unlocked and job.paid_at is None
            assert (await h.inspection_checkout(db, student, quote.id))["reference"] == init["reference"]
            assert len(initialized) == 1 and initialized[0][1] == 5000
            with pytest.raises(NotFoundError):
                await h.confirm(db, init["reference"], owner)
            assert (await h.confirm(db, init["reference"], student))["status"] == "pending"
            assert await db.scalar(select(func.count()).select_from(EmailJob).where(EmailJob.category == "payment")) == 0
            verified.add(init["reference"])
            assert (await h.confirm(db, init["reference"], student))["status"] == "captured"
            assert (await h.confirm(db, init["reference"]))["status"] == "captured"
            assert quote.status == "paid" and job.chat_unlocked and job.conversation_id
            captured = await db.get(Payment, init["payment_id"])
            assert captured.amount == 5000 and captured.fanecto_fee == 1000 and captured.inspector_share == 4000
            assert job.fee_total == 5000
            assert await db.scalar(select(func.count()).select_from(LedgerEntry)) == 1
            await db.commit()
            c = await request_connection(db, student, listing.id)
            assert c.status == "pending" and not c.paid and not c.payment_id
            with pytest.raises(ConflictError):
                await h.roommate_checkout(db, student, c.id)
            await decide_connection(db, user=owner, connection_id=c.id, accept=True)
            assert c.status == "approved" and not c.chat_unlocked
            c, pay = await h.roommate_checkout(db, student, c.id)
            assert not c.paid and c.status == "checkout_pending" and not c.chat_unlocked
            c2, pay2 = await h.roommate_checkout(db, student, c.id)
            assert c2.id == c.id and pay["reference"] == pay2["reference"] and len(initialized) == 2
            assert (await h.confirm(db, pay["reference"], student))["status"] == "pending"
            verified.add(pay["reference"])
            assert (await h.confirm(db, pay["reference"], student))["status"] == "captured"
            assert c.paid and c.chat_unlocked and c.status == "accepted" and c.conversation_id
            assert (await h.confirm(db, pay["reference"]))["status"] == "captured"
            assert await db.scalar(select(func.count()).select_from(Conversation).where(Conversation.context == "roommate")) == 1
            assert await db.scalar(select(func.count()).select_from(Payment)) == 2
            assert await db.scalar(select(func.count()).select_from(LedgerEntry)) == 2
            confirmations = (await db.scalars(select(EmailJob.subject).where(EmailJob.category == "payment", EmailJob.user_id == student.id))).all()
            assert sorted(confirmations) == ["Test · Inspection payment confirmed", "Test · Roommate payment confirmed"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_late_roommate_capture_queues_refund_not_access(monkeypatch):
    monkeypatch.setattr(h.checkout, "mode", lambda: "paystack_test")

    async def initialize(ref, amount, email):
        return "https://checkout.paystack.com/" + ref

    async def verify(ref, amount):
        return True

    monkeypatch.setattr(h.checkout, "initialize", initialize)
    monkeypatch.setattr(h.checkout, "verified", verify)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            student = User(id="s", role="student", email="s@example.org", display_name="Student")
            listing = RoommateListing(id="r", creator_id="owner", title="Room", location="Lagos",
                                      contribution_ngn=100000)
            owner = User(id="owner", role="student", email="owner@example.org", display_name="Owner")
            db.add_all([student, owner, listing])
            await db.commit()
            c = await request_connection(db, student, listing.id)
            await decide_connection(db, user=owner, connection_id=c.id, accept=True)
            c, pay = await h.roommate_checkout(db, student, c.id)
            listing.status = "closed"
            await db.commit()
            assert (await h.confirm(db, pay["reference"], student))["status"] == "review_required"
            assert not c.paid and not c.chat_unlocked and c.status == "payment_review"
            refund = await db.scalar(select(Refund).where(Refund.payment_id == pay["payment_id"]))
            assert refund.status == "initiated"
            assert (await h.confirm(db, pay["reference"]))["status"] == "review_required"
            assert await db.scalar(select(func.count()).select_from(Refund)) == 1
    finally:
        await engine.dispose()


def test_production_payout_requires_explicit_live_enable_and_isolated_tables(monkeypatch):
    from fastapi import HTTPException
    from app.api.v1.endpoints import payouts
    settings = payouts.get_settings()
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "payment_secret_key", "sk_live_fixture")
    monkeypatch.setattr(settings, "payout_test_enabled", True)
    monkeypatch.setattr(settings, "payout_live_enabled", False)
    with pytest.raises(HTTPException):
        payouts.payout_mode()
    monkeypatch.setattr(settings, "payout_live_enabled", True)
    assert payouts.payout_mode() == "live"
    assert payouts.destination_model() is payouts.LiveDestination
    assert payouts.transfer_model() is payouts.LiveTransfer
    assert payouts.payment_providers() == ("paystack",)
    monkeypatch.setattr(settings, "payment_secret_key", "sk_test_fixture")
    with pytest.raises(HTTPException):
        payouts.payout_mode()
    monkeypatch.setattr(settings, "environment", "staging")
    assert payouts.destination_model() is payouts.Destination
    assert payouts.transfer_model() is payouts.Transfer
    assert "paystack" not in payouts.payment_providers()
