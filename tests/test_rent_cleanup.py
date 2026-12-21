from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # register model metadata
from app.database.base import Base
from app.models.messaging import Conversation, ConversationPin, Message, MessageLike, MessageReply
from app.models.payment import Payment
from app.models.platform import RentPaymentRequest as Rent
from app.models.user import User
from app.services.rent_cleanup import cleanup_expired_requests


def request(key, **fields):
    defaults = dict(id=key, property_id="property", from_user_id="owner", to_user_id="tenant",
                    annual_rent=100, fanecto_fee=5, total_payable=105,
                    period_start="2026-12-10", period_end="2027-12-10",
                    due_date="2026-12-20", status="awaiting_acceptance",
                    conversation_id="chat")
    return Rent(**(defaults | fields))


@pytest.mark.asyncio
async def test_cleanup_only_safe_expired_requests_and_their_cards():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            db.add_all([
                User(id="owner", email="owner@example.com", role="landlord", display_name="Owner"),
                User(id="tenant", email="tenant@example.com", role="student", display_name="Tenant"),
                Conversation(id="chat", context="rental"),
                request("expired"),
                request("accepted", status="awaiting_payment"),
                request("already-expired", status="expired"),
                request("still-due", due_date="2026-12-21"),
                request("paid", status="paid", payment_id="paid-payment"),
                request("checkout", checkout_reference="rent-pending"),
                request("url", checkout_url="https://checkout.paystack.com/example"),
                request("hold", reserved_until=datetime(2026, 12, 21, 6, tzinfo=timezone.utc)),
                request("parent"),
                request("renewal", renewal_of="parent", due_date="2026-12-21"),
                request("ledger-linked"),
                request("paid-at", paid_at=datetime(2026, 12, 20, 1, tzinfo=timezone.utc)),
                request("review", status="review_required"),
                request("declined", status="declined"),
                Payment(id="payment", payer_id="tenant", kind="rental", amount=105,
                        idempotency_key="rent-ledger-linked", status="captured"),
                Message(id="card", conversation_id="chat", sender_id="owner",
                        kind="rent", quote_id="expired", body="Rent payment request"),
                Message(id="ordinary", conversation_id="chat", sender_id="tenant", body="Hello"),
                Message(id="paid-card", conversation_id="chat", sender_id="owner",
                        kind="rent", quote_id="paid", body="Rent payment request"),
                Message(id="checkout-card", conversation_id="chat", sender_id="owner",
                        kind="rent", quote_id="checkout", body="Rent payment request"),
            ])
            await db.flush()
            db.add_all([
                MessageLike(message_id="card", user_id="tenant"),
                MessageReply(message_id="ordinary", reply_to_id="card"),
                ConversationPin(conversation_id="chat", message_id="card", pinned_by_id="owner"),
            ])
            await db.commit()
            # Lagos midnight is 23:00 UTC; grace ends 05:00 UTC = 06:00 WAT.
            assert await cleanup_expired_requests(db, at=datetime(2026, 12, 21, 4, 59, tzinfo=timezone.utc)) == 0
            cutoff = datetime(2026, 12, 21, 5, tzinfo=timezone.utc)
            assert await cleanup_expired_requests(db, at=cutoff) == 3
            await db.commit()
            assert await cleanup_expired_requests(db, at=cutoff) == 0
            remaining = set(await db.scalars(select(Rent.id)))
            assert remaining == {"still-due", "paid", "checkout", "url", "hold",
                                 "parent", "renewal", "ledger-linked", "paid-at", "review", "declined"}
            assert set(await db.scalars(select(Message.id))) == {"ordinary", "paid-card", "checkout-card"}
            assert not list(await db.scalars(select(MessageLike.message_id)))
            assert not list(await db.scalars(select(MessageReply.message_id)))
            assert not list(await db.scalars(select(ConversationPin.message_id)))
            assert await db.get(Payment, "payment") is not None
    finally:
        await engine.dispose()
