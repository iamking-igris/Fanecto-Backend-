from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from app.core.permissions import can_manage_property
from app.integrations.payments.factory import get_payment_provider
from app.models.payment import LedgerEntry, Payment
from app.models.platform import Notification, RentPaymentRequest
from app.models.property import Property
from app.models.user import User
from app.services.inspection_finance import rental_platform_fee
from app.services.property_status import STATUS_PUBLISHED, STATUS_RENTED, mark_property_rented


async def create_rent_request(
    db: AsyncSession,
    *,
    user: User,
    property_id: str,
    to_user_id: str,
    annual_rent: int,
    period_start: str,
    period_end: str,
    due_date: str,
    notes: str | None = None,
) -> RentPaymentRequest:
    prop = await db.get(Property, property_id)
    if not prop:
        raise NotFoundError("Property not found")
    if not can_manage_property(
        role=user.role, owner_id=prop.owner_user_id, agent_id=prop.agent_user_id, user_id=user.id
    ):
        raise ForbiddenError("Not allowed to request rent for this property")
    if prop.status != STATUS_PUBLISHED or prop.deleted_at is not None:
        raise ConflictError("Rent can only be requested for a published listing")
    if annual_rent <= 0:
        raise ValidationAppError("Invalid rent amount")
    fee = rental_platform_fee(annual_rent)
    req = RentPaymentRequest(
        property_id=property_id,
        from_user_id=user.id,
        to_user_id=to_user_id,
        annual_rent=annual_rent,
        fanecto_fee=fee,
        total_payable=annual_rent + fee,
        period_start=period_start,
        period_end=period_end,
        due_date=due_date,
        notes=notes,
        status="awaiting_payment",
    )
    db.add(req)
    db.add(
        Notification(
            user_id=to_user_id,
            title="New rent payment request",
            body="A rent payment request was created for you.",
            kind="rent",
            link="/payments",
        )
    )
    await db.flush()
    return req


async def pay_rent_request(
    db: AsyncSession,
    *,
    user: User,
    request_id: str,
) -> Payment:
    req = await db.get(RentPaymentRequest, request_id, with_for_update=True)
    if not req:
        raise NotFoundError("Payment request not found")
    if req.to_user_id != user.id:
        raise ForbiddenError("This rent request is not addressed to you")
    if req.status != "awaiting_payment":
        raise ConflictError("Request is not awaiting payment")

    prop = await db.get(Property, req.property_id)
    if prop is None:
        raise NotFoundError("Property not found")
    if prop.status == "deleted" or prop.deleted_at is not None:
        raise ConflictError("This listing is no longer available")
    if prop.status == "rented" or prop.rented_at is not None:
        raise ConflictError("This property is already rented")
    if prop.status != STATUS_PUBLISHED:
        raise ConflictError("Rent can only be paid for a published listing")
    if prop.available_units < 1:
        raise ConflictError("No units are available on this listing")

    provider = get_payment_provider()
    reference = f"rent-{uuid.uuid4()}"
    intent = await provider.create_payment(
        amount=req.total_payable,
        currency="NGN",
        reference=reference,
        email=user.email,
        metadata={"kind": "rental", "request_id": request_id},
    )
    verified = await provider.verify_payment(reference=intent.reference)
    if verified.status != "captured":
        raise ConflictError("Payment not completed")

    payment = Payment(
        id=str(uuid.uuid4()),
        rental_owner_id=prop.owner_user_id,
        rental_agent_id=prop.agent_user_id,
        kind="rental",
        payer_id=user.id,
        amount=req.total_payable,
        status="captured",
        provider=provider.name,
        provider_reference=intent.reference,
        idempotency_key=f"rent-{request_id}",
        property_id=req.property_id,
        fanecto_fee=req.fanecto_fee,
        inspector_share=0,
    )
    db.add(payment)
    req.status = "paid"
    req.payment_id = payment.id
    req.paid_at = datetime.now(timezone.utc)
    db.add(
        LedgerEntry(
            entry_type="rent_payment_captured",
            amount=req.total_payable,
            payment_id=payment.id,
            user_id=user.id,
            note=f"Rent {req.period_start}–{req.period_end}; platform fee {req.fanecto_fee}",
        )
    )
    # Same transaction as the captured rental payment. Inspection and roommate
    # payments do not come through here. A retry of an already-paid request
    # never reaches this line. While units remain, this decrements
    # available_units and leaves the listing published. The last unit marks
    # it rented. A second call after the listing is rented does not notify
    # again or replace the renter.
    rented = await mark_property_rented(
        db,
        property_id=req.property_id,
        renter_user_id=user.id,
        rented_at=req.paid_at,
    )
    if rented.status == STATUS_RENTED and rented.rented_by_user_id != user.id:
        raise ConflictError("This property is already rented")
    await db.flush()
    return payment


async def list_rent_requests_for_user(db: AsyncSession, *, user: User) -> list[RentPaymentRequest]:
    result = await db.execute(
        select(RentPaymentRequest)
        .where(
            (RentPaymentRequest.to_user_id == user.id) | (RentPaymentRequest.from_user_id == user.id)
        )
        .order_by(RentPaymentRequest.created_at.desc())
        .limit(100)
    )
    return list(result.scalars().all())
