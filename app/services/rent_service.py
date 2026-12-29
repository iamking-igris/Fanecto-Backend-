"""A rent request is the immutable agreement; paid requests are the tenancy schedule."""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from app.core.permissions import can_manage_property
from app.integrations.payments import rental_checkout as checkout
from app.models.messaging import Conversation, ConversationParticipant, Message
from app.models.payment import LedgerEntry, Payment, Refund
from app.models.platform import AgentAgreement, Notification, RentPaymentRequest as Rent
from app.models.property import Property
from app.models.user import User
from app.services.inspection_finance import rental_platform_fee
from app.services.property_status import mark_property_rented

LAGOS = ZoneInfo("Africa/Lagos")
OPEN = ("awaiting_acceptance", "awaiting_payment")
MAX_RENT_MONTHS = 120


def now():
    return datetime.now(timezone.utc)


def today():
    return now().astimezone(LAGOS).date()


def active_hold(req):
    # SQLite returns a naive UTC datetime.
    return req.reserved_until and req.reserved_until.replace(tzinfo=timezone.utc) > now()


def notice(db, uid, title, req, role="student"):
    link = f"/{role}/payments" if role in ("agent", "landlord") else "/payments"
    db.add(Notification(user_id=uid, title=title, body=req.property_title or "Rental",
                        kind="rent", link=link))


def chat(db, req, sender, body, card=False):
    if req.conversation_id:
        db.add(Message(conversation_id=req.conversation_id, sender_id=sender, body=body,
                       kind="rent" if card else "system", quote_id=req.id if card else None))


async def check_listing(db, req, *, reserve=False):
    prop = await db.get(Property, req.property_id, with_for_update=True)
    if not prop or prop.deleted_at is not None or prop.status == "deleted":
        raise ConflictError("This listing is no longer available")
    provider = await db.get(User, req.from_user_id)
    if not provider or provider.account_status != "active" or not can_manage_property(
        role=provider.role, owner_id=prop.owner_user_id, agent_id=prop.agent_user_id, user_id=provider.id
    ):
        raise ForbiddenError("The sender cannot manage this listing")
    if provider.role == "landlord" or prop.owner_user_id != provider.id:
        from app.services.rental_safety import ensure_active
        await ensure_active(db, prop.owner_user_id)
    if provider.role == "agent" and provider.id != prop.owner_user_id:
        from app.services.agent_listing_policy import can_publish_agent
        agreement = await db.scalar(select(AgentAgreement.id).where(
            AgentAgreement.property_id == prop.id, AgentAgreement.status == "active",
            AgentAgreement.agent_id == provider.id))
        if not agreement or not can_publish_agent(provider):
            raise ForbiddenError("Agent management authorization is no longer active")
    if req.renewal_of:
        previous = await db.get(Rent, req.renewal_of)
        if not previous or not previous.months or previous.status != "paid" or (
            previous.from_user_id, previous.to_user_id, previous.property_id, previous.period_end
        ) != (req.from_user_id, req.to_user_id, req.property_id, req.period_start):
            raise ConflictError("Renewals must continue the same tenancy without a gap")
        if previous.period_end < today().isoformat() or await db.scalar(select(Rent.id).where(
            Rent.renewal_of == previous.id, Rent.status == "paid"
        )):
            raise ConflictError("This tenancy has expired or has already been renewed")
        if not await valid_payment(db, previous):
            raise ConflictError("The original payment is not active")
        if prop.total_units == 1 and prop.rented_by_user_id != req.to_user_id:
            raise ConflictError("The unit has been relisted")
    else:
        if prop.status == "rented" or prop.rented_at is not None:
            raise ConflictError("This property is already rented")
        if prop.status != "published":
            raise ConflictError("Rent requires a published listing")
        if reserve:
            held = await db.scalar(select(func.count()).select_from(Rent).where(
                Rent.property_id == prop.id, Rent.id != req.id, Rent.renewal_of.is_(None),
                Rent.status == "awaiting_payment", Rent.reserved_until > now(),
            ))
            if prop.available_units <= held:
                raise ConflictError("No units available. Another checkout may be in progress.")
    return prop


def unrefunded():
    return ~select(Refund.id).where(
        Refund.payment_id == Payment.id, Refund.status.not_in(["failed", "cancelled"])
    ).exists()


async def valid_payment(db, req):
    return await db.scalar(select(Payment.id).where(
        Payment.id == req.payment_id, Payment.status.in_(["captured", "settlement_pending", "settled"]),
        unrefunded(),
    ))


def rental_term(start: date, months: int | None, end: date | None) -> tuple[date, int]:
    """Resolve exactly one duration input; stored dates are authoritative.

    Keep months positive for existing tenancy/legacy-record detection. For a
    partial calendar month, round up only this compatibility field, not expiry.
    """
    if (months is None) == (end is None):
        raise ValidationAppError("Choose a duration in months or an exact end date")
    if months is not None:
        from app.services.platform_settings import setting

        max_months = int(setting("rent.max_rent_months", MAX_RENT_MONTHS) or MAX_RENT_MONTHS)
        if not 1 <= months <= max_months:
            raise ValidationAppError(f"Rent duration must be between 1 and {max_months} months")
        try:
            return start + relativedelta(months=months), months
        except (ValueError, OverflowError):
            raise ValidationAppError("Tenancy end date is out of range")
    assert end is not None
    if end <= start:
        raise ValidationAppError("Tenancy end date must be after the start date")
    try:
        from app.services.platform_settings import setting

        max_months = int(setting("rent.max_rent_months", MAX_RENT_MONTHS) or MAX_RENT_MONTHS)
        limit = start + relativedelta(months=max_months)
    except (ValueError, OverflowError):
        limit = date.max
    if end > limit:
        raise ValidationAppError("Rent duration cannot exceed 10 years")
    count = (end.year - start.year) * 12 + end.month - start.month
    if start + relativedelta(months=count) < end:
        count += 1
    return end, max(1, count)


async def create_rent_request(db: AsyncSession, *, user: User, body):
    end, term_months = rental_term(body.period_start, body.months, body.period_end)
    # annual_rent is the legacy wire name for rent for the whole agreed term.
    amount = body.annual_rent
    fee = rental_platform_fee(amount)
    req = Rent(
        id=str(uuid.uuid4()), property_id=body.property_id, from_user_id=user.id,
        to_user_id=body.to_user_id, annual_rent=amount, deposit=body.deposit,
        total_payable=amount + body.deposit + fee, fanecto_fee=fee,
        conversation_id=body.conversation_id, renewal_of=body.renewal_of,
        period_start=body.period_start.isoformat(), months=term_months,
        period_end=end.isoformat(),
        notes=(body.notes or "").strip() or None, due_date=body.due_date.isoformat(),
        status="awaiting_acceptance",
    )
    prop = await check_listing(db, req)
    if req.deposit and not req.notes:
        raise ValidationAppError("Include the deposit return conditions in the terms")
    if not today() <= body.due_date <= body.period_start:
        raise ValidationAppError("Payment deadline must be between today and the tenancy start")
    tenant = await db.get(User, req.to_user_id)
    thread = await db.get(Conversation, req.conversation_id)
    participants = set(await db.scalars(select(ConversationParticipant.user_id).where(
        ConversationParticipant.conversation_id == req.conversation_id)))
    if (not tenant or tenant.role not in ("student", "seeker") or tenant.account_status != "active"
            or not thread or thread.context != "rental" or thread.property_id != prop.id
            or thread.restricted or participants != {tenant.id, user.id}):
        raise ForbiddenError("Select this property's rental chat with the tenant")
    if req.notes:
        from app.services.rental_safety import screen
        await screen(db, user, thread, req.notes, source="terms")
    # The listing lock serializes offers and reservations for a given property.
    outstanding = await db.scalar(select(Rent.id).where(
        Rent.property_id == prop.id, Rent.to_user_id == tenant.id,
        Rent.status.in_(OPEN), Rent.due_date >= today().isoformat(),
    ))
    if outstanding:
        raise ConflictError("Withdraw or decline the open request before revising the agreement")
    # Freeze the management entitlement at the time of the rental offer.
    req.management_commission = 0
    if prop.agent_user_id and prop.agent_user_id != prop.owner_user_id:
        agreement = await db.scalar(select(AgentAgreement).where(
            AgentAgreement.property_id == prop.id, AgentAgreement.agent_id == prop.agent_user_id,
            AgentAgreement.status == "active"))
        if agreement:
            req.management_agent_id = agreement.agent_id
            req.management_commission = amount * agreement.commission_value // 100
        else:
            # Older listings may have a manually assigned agent and no frozen
            # commission. Keep that agent on the rental and default commission
            # to 0 so payout review can still split with an explicit amount.
            req.management_agent_id = prop.agent_user_id
            req.management_commission = 0
    req.property_title = prop.title
    req.provider_name, req.tenant_name = user.display_name, tenant.display_name
    db.add(req)
    chat(db, req, user.id, "Rent renewal request" if req.renewal_of else "Rent payment request", True)
    notice(db, tenant.id, "New rent payment request", req)
    await db.flush()
    return req


async def locked(db, request_id, user, *, sender=False):
    req = await db.get(Rent, request_id, with_for_update=True)
    if not req:
        raise NotFoundError("Payment request not found")
    if user.id != (req.from_user_id if sender else req.to_user_id):
        raise ForbiddenError("Not your request")
    if req.status not in OPEN:
        raise ConflictError("Request is no longer awaiting payment")
    return req


async def respond(db, user, request_id, action):
    req = await locked(db, request_id, user, sender=action == "withdraw")
    provider = await db.get(User, req.from_user_id)
    if action == "accept":
        if checkout.mode() == "disabled":
            raise ConflictError("Rent checkout has not been enabled")
        if req.due_date < today().isoformat() or req.checkout_reference:
            raise ConflictError("Request expired or checkout already started")
        await check_listing(db, req, reserve=True)
        if req.accepted_at and active_hold(req):
            return req
        if not req.accepted_at:
            req.accepted_at = now()
            notice(db, provider.id, "Rental agreement accepted", req, provider.role)
            chat(db, req, user.id, "Rental agreement accepted. Payment pending.")
        req.status = "awaiting_payment"
        req.reserved_until = now() + timedelta(minutes=15)
    else:
        if req.checkout_reference and active_hold(req):
            raise ConflictError("Checkout is still in progress")
        if action == "withdraw" and req.accepted_at and active_hold(req):
            raise ConflictError("Wait until the tenant’s reservation ends")
        req.status = "cancelled" if action == "withdraw" else "declined"
        req.reserved_until = None
        title = "Rental request withdrawn" if action == "withdraw" else "Rental request declined"
        notice(db, req.to_user_id if action == "withdraw" else provider.id, title, req,
               "student" if action == "withdraw" else provider.role)
        chat(db, req, user.id, title)
    await db.flush()
    return req


async def pay_rent_request(db, *, user, request_id):
    req = await locked(db, request_id, user)
    prop = await check_listing(db, req, reserve=True)
    if not req.accepted_at or req.status != "awaiting_payment":
        raise ConflictError("Accept the rental agreement first")
    if not active_hold(req) or req.due_date < today().isoformat():
        raise ConflictError("Reservation expired. Review the request again.")
    mode = checkout.mode()
    if mode == "disabled":
        raise ConflictError("Rent checkout has not been enabled")
    if req.checkout_reference:
        if not mode.startswith("paystack"):
            raise ConflictError("Check payment status")
        expected = "rent-test-" if mode == "paystack_test" else "rent-live-"
        if not req.checkout_reference.startswith(expected) and (mode == "paystack" or req.checkout_reference.startswith("rent-live-")):
            raise ConflictError("This checkout belongs to another payment environment. Check payment status.")
        if req.checkout_url:
            return {"status": "pending", "checkout_url": req.checkout_url}
        # Never generate a new reference after an uncertain initialization.
    else:
        prefix = "rent-test-" if mode == "paystack_test" else "rent-live-" if mode == "paystack" else "rent-"
        req.checkout_reference = prefix + uuid.uuid4().hex
        if mode == "mock":
            return await capture(db, req, prop, mode)
    await db.commit()
    req = await db.get(Rent, request_id, with_for_update=True, populate_existing=True)
    if req.payment_id:
        return {"status": req.status, "payment_id": req.payment_id}
    if not req.checkout_url:
        req.checkout_url = await checkout.initialize(req.checkout_reference, req.total_payable, user.email)
    return {"status": "pending", "checkout_url": req.checkout_url}


async def confirm(db, reference, user=None):
    req = await db.scalar(select(Rent).where(Rent.checkout_reference == reference).with_for_update())
    if not req or (user and req.to_user_id != user.id):
        raise NotFoundError("Checkout not found")
    if req.payment_id:
        payment = await db.get(Payment, req.payment_id)
        return {"status": req.status, "payment_id": req.payment_id, "provider": payment.provider if payment else None}
    mode = checkout.mode()
    if (reference.startswith("rent-test-") and mode != "paystack_test") or (reference.startswith("rent-live-") and mode != "paystack"):
        raise ConflictError("Checkout belongs to another payment environment")
    if not await checkout.verified(reference, req.total_payable):
        return {"status": "pending"}
    # A late bank transfer must never take a unit from another student.
    prop = None
    if req.status == "awaiting_payment" and active_hold(req):
        try:
            prop = await check_listing(db, req, reserve=True)
        except (ConflictError, ForbiddenError):
            pass
    return await capture(db, req, prop, checkout.mode())


async def capture(db, req, prop, mode):
    accepted = prop is not None
    payment = Payment(
        id=str(uuid.uuid4()), kind="rental", payer_id=req.to_user_id,
        rental_owner_id=prop.owner_user_id if accepted else None,
        rental_agent_id=(
            req.management_agent_id
            or (
                prop.agent_user_id
                if prop.agent_user_id and prop.agent_user_id != prop.owner_user_id
                else None
            )
        ) if accepted else None,
        management_commission=req.management_commission if accepted else None,
        amount=req.total_payable, status="captured" if accepted else "review_required",
        provider=mode, provider_reference=req.checkout_reference,
        idempotency_key=f"rent-{req.id}", property_id=req.property_id,
        fanecto_fee=req.fanecto_fee if accepted else 0, inspector_share=0,
    )
    db.add(payment)
    req.status = "paid" if accepted else "review_required"
    req.payment_id, req.paid_at = payment.id, now()
    req.reserved_until = req.checkout_url = None
    db.add(LedgerEntry(
        entry_type="rent_payment_captured" if accepted else "rent_payment_review",
        amount=payment.amount, payment_id=payment.id, user_id=req.to_user_id,
        note=f"Rent {req.annual_rent}; refundable deposit {req.deposit}; fee {payment.fanecto_fee}",
    ))
    if not accepted:
        db.add(Refund(payment_id=payment.id, amount=payment.amount,
                      status="initiated", reason="rental_reservation_expired"))
    if accepted and not req.renewal_of:
        await mark_property_rented(db, property_id=req.property_id,
                                   renter_user_id=req.to_user_id, rented_at=req.paid_at)
    provider = await db.get(User, req.from_user_id)
    prefix = "" if mode == "paystack" else "Test · "
    title = prefix + ("Rent payment confirmed" if accepted else "Payment under review — tenancy not confirmed")
    notice(db, req.to_user_id, title, req)
    notice(db, req.from_user_id, title, req, provider.role if provider else "landlord")
    if accepted:
        for uid, role in [(payment.rental_owner_id, "landlord"), (payment.rental_agent_id, "agent")]:
            if uid and uid not in {req.from_user_id, req.to_user_id}:
                notice(db, uid, title, req, role)
    chat(db, req, req.to_user_id, title)
    await db.flush()
    return {"payment_id": payment.id, "status": payment.status,
            "amount": payment.amount, "provider": mode}


async def reminders(db, user_id=None):
    """Safe on repeated runs: one durable notification per party, term and threshold."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    day = today()
    rows = select(Rent, User.role, Payment.provider).join(User, User.id == Rent.from_user_id).join(
        Payment, Payment.id == Rent.payment_id
    ).where(Rent.status == "paid", Rent.months.is_not(None), Rent.period_end > day.isoformat(),
            Rent.period_end <= (day + timedelta(days=60)).isoformat(),
            Payment.status.in_(["captured", "settled", "settlement_pending"]), unrefunded(),
            Rent.id.not_in(select(Rent.renewal_of).where(Rent.renewal_of.is_not(None), Rent.status == "paid")))
    if user_id:
        rows = rows.where((Rent.to_user_id == user_id) | (Rent.from_user_id == user_id))
    for req, role, provider in await db.execute(rows):
        left = (date.fromisoformat(req.period_end) - day).days
        threshold = next(d for d in (7, 30, 60) if left <= d)
        for uid, link in [(req.to_user_id, "/payments"), (req.from_user_id, f"/{role}/payments")]:
            if user_id and uid != user_id:
                continue
            key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"rent:{req.id}:{uid}:{threshold}"))
            title = ("" if provider == "paystack" else "Test · ") + "Tenancy expiring"
            inserted = await db.scalar(insert(Notification).values(
                id=key, user_id=uid, title=title, kind="rent", link=link,
                body=f"{req.property_title} expires on {req.period_end}.",
            ).on_conflict_do_nothing(index_elements=["id"]).returning(Notification.id))
            if inserted:
                from app.services.push_delivery import enqueue_notification
                await db.run_sync(lambda session: enqueue_notification(session, uid, "rent", title, link, key))
                from app.core.config import get_settings
                from app.services.email_delivery import enqueue
                cfg = get_settings()
                if cfg.email_transactional_enabled and (provider == "paystack" or cfg.email_test_events):
                    enqueue(db, uid, "activity", title, "Your tenancy is approaching its end date. Sign in to review the details.", link)

