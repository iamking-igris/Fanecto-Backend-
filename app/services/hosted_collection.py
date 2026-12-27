"""Hosted checkout for inspection quotes and roommate connection fees.

Payment rows are saved before redirect. Only a verified provider response can
unlock a job/connection. Money remains in the original provider environment.
"""
import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from app.core.config import get_settings
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from app.integrations.payments import rental_checkout as checkout
from app.models.inspection import Inspection, InspectionAccessAuthorization, InspectionQuote
from app.models.payment import LedgerEntry, Payment, Refund
from app.models.platform import Notification
from app.models.property import Property
from app.models.roommate import RoommateConnection, RoommateListing
from app.services import roommate_service as roommates

CAPTURED = {"captured", "settlement_pending", "settled"}


def metadata(p):
    return json.loads(p.meta_json or "{}")


def result(p):
    data = dict(payment_id=p.id, reference=p.provider_reference, status=p.status,
                amount=p.amount, provider=p.provider)
    if p.status == "initiated":
        data.update(status="pending", checkout_url=metadata(p).get("checkout_url"))
    return data


def new_payment(user, kind, amount, key, **fields):
    mode = checkout.mode()
    if mode == "disabled":
        raise ConflictError("Online checkout is not enabled")
    if amount <= 0 or amount > 1_000_000_000:
        raise ValidationAppError("Invalid payment amount")
    prefix = "insp" if kind == "inspection" else "rm"
    return Payment(id=str(uuid.uuid4()), kind=kind, payer_id=user.id, amount=amount,
                   currency="NGN", status="initiated", provider=mode,
                   provider_reference=f"{prefix}-{uuid.uuid4().hex}",
                   idempotency_key=key, **fields)


async def start(db, payment, user):
    if payment.status != "initiated":
        return result(payment)
    if payment.provider != checkout.mode():
        raise ConflictError("This checkout belongs to a different payment environment")
    if payment.provider == "mock":
        return await confirm(db, payment.provider_reference, user, internal_mock=True)
    # Keep the reference even if Paystack or the network fails. Retrying the
    # same reference cannot create a second charge for this intent.
    await db.commit()
    p = await db.get(Payment, payment.id, with_for_update=True, populate_existing=True)
    if p.status != "initiated":
        return result(p)
    meta = metadata(p)
    if not meta.get("checkout_url"):
        meta["checkout_url"] = await checkout.initialize(p.provider_reference, p.amount, user.email)
        p.meta_json = json.dumps(meta)
    return result(p)


async def inspection_checkout(db, user, quote_id):
    quote = await db.get(InspectionQuote, quote_id)
    if not quote:
        raise NotFoundError("Quote not found")
    job = await db.get(Inspection, quote.inspection_id, with_for_update=True)
    if not job or job.seeker_id != user.id or user.role not in {"student", "seeker"}:
        raise ForbiddenError("Not your inspection")
    await db.refresh(quote, with_for_update=True)
    if quote.payment_id:
        p = await db.get(Payment, quote.payment_id)
        if p and p.payer_id == user.id and p.kind == "inspection" and p.inspection_id == job.id:
            if p.status == "initiated" and (quote.status not in {"accepted", "payment_pending"} or job.paid_at):
                raise ConflictError("Quote was replaced. Check your original payment in history.")
            return await start(db, p, user)
        raise ConflictError("Invalid payment association")
    if quote.status not in {"accepted", "payment_pending"} or job.status != "payment_pending" or job.paid_at:
        raise ConflictError("Quote is not payable")
    if quote.expires_at and quote.expires_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
        raise ConflictError("Quote expired")
    if await db.scalar(select(InspectionQuote.id).where(
            InspectionQuote.inspection_id == job.id, InspectionQuote.version > quote.version)):
        raise ConflictError("Quote was replaced")
    p = new_payment(user, "inspection", quote.total_payable, "inspection-" + quote.id,
                    inspection_id=job.id, property_id=job.property_id,
                    fanecto_fee=quote.fanecto_share, inspector_share=quote.inspector_share)
    db.add(p)
    quote.payment_id = p.id
    await db.flush()
    return await start(db, p, user)


async def roommate_checkout(db, user, connection_id):
    connection = await db.get(RoommateConnection, connection_id)
    if not connection or connection.seeker_id != user.id or user.role not in {"student", "seeker"}:
        raise NotFoundError("Connection not found")
    listing = await db.get(RoommateListing, connection.listing_id, with_for_update=True, populate_existing=True)
    await db.refresh(connection, with_for_update=True)
    if connection.paid and connection.status == "accepted" and connection.payment_id:
        p = await db.get(Payment, connection.payment_id)
        if p and p.payer_id == user.id and p.roommate_connection_id == connection.id:
            return connection, result(p)
    if not roommates.available(listing) or roommates.expired(connection):
        raise ConflictError("The listing or approval has expired. Request again if available.")
    if connection.status not in {"approved", "checkout_pending"} or connection.paid:
        raise ConflictError("The owner must approve your request before checkout")
    if connection.payment_id:
        p = await db.get(Payment, connection.payment_id)
        if not p or p.payer_id != user.id or p.kind != "roommate" or p.roommate_connection_id != connection.id:
            raise ConflictError("Invalid payment association")
    else:
        from app.services.platform_settings import roommate_connection_fee_ngn

        fee = roommate_connection_fee_ngn()
        p = new_payment(user, "roommate", fee, "roommate-" + connection.id,
                        roommate_connection_id=connection.id, fanecto_fee=fee, inspector_share=0)
        connection.payment_id = p.id
        connection.status = "checkout_pending"
        db.add(p)
        await db.flush()
    payment = await start(db, p, user)
    await db.refresh(connection)
    return connection, payment


async def confirm(db, reference, user=None, *, internal_mock=False):
    p = await db.scalar(select(Payment).where(Payment.provider_reference == reference))
    if not p or p.kind not in {"inspection", "roommate"} or (user and p.payer_id != user.id):
        raise NotFoundError("Checkout not found")
    # Lock the business object before the payment, consistently with initiation.
    if p.kind == "inspection":
        job = await db.get(Inspection, p.inspection_id, with_for_update=True, populate_existing=True)
        quote = await db.scalar(select(InspectionQuote).where(InspectionQuote.payment_id == p.id).with_for_update())
    else:
        connection = await db.get(RoommateConnection, p.roommate_connection_id)
        listing = await db.get(RoommateListing, connection.listing_id, with_for_update=True, populate_existing=True) if connection else None
        if connection:
            await db.refresh(connection, with_for_update=True)
    await db.refresh(p, with_for_update=True)
    if p.status != "initiated":
        return result(p)
    if p.provider != checkout.mode():
        raise ConflictError("Switching environments cannot confirm an existing checkout")
    if p.provider == "mock":
        if not internal_mock:
            raise ForbiddenError("Mock capture is local only")
    elif not await checkout.verified(reference, p.amount):
        return result(p)
    if p.kind == "inspection":
        valid = (job and quote and quote.inspection_id == job.id and job.seeker_id == p.payer_id
                 and not job.paid_at and job.status == "payment_pending"
                 and quote.status in {"accepted", "payment_pending"} and quote.total_payable == p.amount
                 and quote.inspector_share == p.inspector_share and quote.fanecto_share == p.fanecto_fee
                 and not await db.scalar(select(InspectionQuote.id).where(
                      InspectionQuote.inspection_id == job.id, InspectionQuote.version > quote.version))
                 and (not quote.expires_at or quote.expires_at.replace(tzinfo=timezone.utc) >= datetime.now(timezone.utc)))
    else:
        valid = (connection and roommates.available(listing) and connection.payment_id == p.id
                 and connection.seeker_id == p.payer_id and connection.status == "checkout_pending"
                 and not roommates.expired(connection) and not connection.paid)
    p.status = "captured" if valid else "review_required"
    meta = metadata(p)
    meta.pop("checkout_url", None)
    p.meta_json = json.dumps(meta)
    db.add(LedgerEntry(entry_type=p.kind + ("_payment_captured" if valid else "_payment_review"),
            amount=p.amount, payment_id=p.id, inspection_id=p.inspection_id, user_id=p.payer_id))
    if not valid:
        if p.kind == "roommate" and connection and not connection.paid:
            connection.status = "payment_review"
        db.add(Notification(user_id=p.payer_id, title="Payment under review", body="Payment received after the request changed. Contact support; do not pay again.", kind="payment", link="/payments"))
        db.add(Refund(payment_id=p.id, inspection_id=p.inspection_id, amount=p.amount,
                      reason="request_changed_before_capture", status="initiated"))
    elif p.kind == "inspection":
        from app.services.messaging_service import ensure_inspection_conversation
        quote.status = "paid"
        job.status, job.chat_unlocked = "awaiting_property_authorization", True
        job.paid_at, job.fee_total = datetime.now(timezone.utc), p.amount
        job.property_authorization_status, job.payout_status = "pending", "pending"
        db.add(InspectionAccessAuthorization(inspection_id=job.id, actor_user_id=p.payer_id,
                 actor_role="student", status="pending", note="Awaiting landlord or authorized agent"))
        await ensure_inspection_conversation(db, inspection=job)
        from app.services.inspection_service import add_inspection_notification, queue_inspection_updated
        await add_inspection_notification(db, user_id=p.payer_id, title="Inspection payment confirmed", body="Your payment is confirmed. Await property access approval.")
        await add_inspection_notification(
            db,
            user_id=job.inspector_id,
            title="Inspection payment confirmed",
            body="Await property access approval.",
        )
        prop = await db.get(Property, job.property_id)
        if prop:
            await add_inspection_notification(
                db,
                user_id=prop.owner_user_id,
                title="Inspection awaiting property access",
                body="A paid inspection needs your access decision.",
            )
            if prop.agent_user_id and prop.agent_user_id != prop.owner_user_id:
                await add_inspection_notification(
                    db,
                    user_id=prop.agent_user_id,
                    title="Inspection awaiting property access",
                    body="A paid inspection needs an access decision.",
                )
        await queue_inspection_updated(db, job)
    else:
        connection.paid = True
        await roommates.unlock_chat(db, connection)
        roommates.notify(db, connection.creator_id, "Roommate connection ready", "The student paid the connection fee. Your chat is now open.", tab="requests")
        roommates.notify(db, connection.seeker_id, "Roommate payment confirmed", "Your connection is ready. Open Messages to chat.")
    await db.flush()
    return result(p)
