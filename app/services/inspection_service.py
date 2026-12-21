from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from app.core.permissions import (
    Role,
    can_act_on_inspection_as_client,
    can_act_on_inspection_as_inspector,
    can_manage_property,
    is_seeker_role,
)
from app.models.inspection import Inspection, InspectionAccessAuthorization, InspectionQuote, InspectionReport
from app.models.payment import LedgerEntry, Payment, Refund
from app.models.platform import Notification
from app.models.property import Property
from app.models.user import User
from app.services.inspection_finance import calculate_inspection_fees
from app.core.config import get_settings
import uuid


OPEN_INSPECTION_BLOCK = {
    "cancelled",
    "completed",
    "report_ready",
    "settled",
    "declined",
    "access_declined",
}


async def start_inspection_inquiry(
    db: AsyncSession,
    *,
    user: User,
    property_id: str,
    inspector_id: str,
) -> Inspection:
    if not is_seeker_role(user.role):
        raise ForbiddenError("Only students and apartment seekers can request inspections")

    prop = await db.get(Property, property_id)
    if not prop or prop.status not in {"published", "reserved"}:
        raise NotFoundError("Property not available")

    inspector = await db.get(User, inspector_id)
    if not inspector or inspector.role != Role.INSPECTOR.value:
        raise NotFoundError("Inspector not found")
    if not inspector.inspector_activated and user.role != "admin":
        # Allow inactive in early phases only if product later tightens — still record for ops
        pass

    existing = await db.execute(
        select(Inspection).where(
            Inspection.property_id == property_id,
            Inspection.seeker_id == user.id,
            Inspection.inspector_id == inspector_id,
        )
    )
    for ins in existing.scalars().all():
        if ins.status not in OPEN_INSPECTION_BLOCK:
            return ins

    inspection = Inspection(
        property_id=property_id,
        seeker_id=user.id,
        inspector_id=inspector_id,
        status="requested",
        chat_unlocked=False,
        property_authorization_status="not_required",
        report_status="not_submitted",
        payout_status="not_applicable",
        fee_total=0,
    )
    db.add(inspection)
    await db.flush()
    return inspection


async def create_quote(
    db: AsyncSession,
    *,
    user: User,
    inspection_id: str,
    scheduled_at: datetime,
    inspection_fee: int,
    transport_fee: int = 0,
    other_fee: int = 0,
    other_label: str | None = None,
    note: str | None = None,
) -> InspectionQuote:
    inspection = await db.get(Inspection, inspection_id)
    if not inspection:
        raise NotFoundError("Inspection not found")
    if not can_act_on_inspection_as_inspector(role=user.role, inspector_id=inspection.inspector_id, user_id=user.id):
        raise ForbiddenError("Only the assigned inspector can quote")
    if inspection.status in OPEN_INSPECTION_BLOCK - {"requested", "payment_pending"}:
        if inspection.status not in {"requested", "payment_pending"}:
            raise ConflictError("Inspection is not open for a new quote")

    fees = calculate_inspection_fees(
        inspection_fee=inspection_fee,
        transport_fee=transport_fee,
        other_fee=other_fee,
        other_label=other_label,
    )

    # Supersede open quotes
    open_q = await db.execute(
        select(InspectionQuote).where(
            InspectionQuote.inspection_id == inspection_id,
            InspectionQuote.status.in_(["awaiting_student", "accepted", "payment_pending"]),
        )
    )
    version = 1
    for q in open_q.scalars().all():
        version = max(version, q.version + 1)
        q.status = "superseded"

    quote = InspectionQuote(
        inspection_id=inspection_id,
        version=version,
        inspection_fee=fees.inspection_fee,
        transport_fee=fees.transport_fee,
        other_fee=fees.other_fee,
        other_label=fees.other_label,
        total_payable=fees.total_payable,
        fanecto_share=fees.fanecto_share,
        inspector_share=fees.inspector_share,
        scheduled_at=scheduled_at,
        status="awaiting_student",
        note=note,
    )
    db.add(quote)
    inspection.status = "payment_pending" if inspection.status == "requested" else inspection.status
    db.add(
        Notification(
            user_id=inspection.seeker_id,
            title="Inspection quote received",
            body="An inspector sent a quote for your inspection request.",
            kind="inspection",
            link="/inspections",
        )
    )
    await db.flush()
    return quote


async def respond_quote(
    db: AsyncSession,
    *,
    user: User,
    quote_id: str,
    action: str,
) -> InspectionQuote:
    quote = await db.get(InspectionQuote, quote_id)
    if not quote:
        raise NotFoundError("Quote not found")
    inspection = await db.get(Inspection, quote.inspection_id)
    if not inspection:
        raise NotFoundError("Inspection not found")
    if not can_act_on_inspection_as_client(role=user.role, seeker_id=inspection.seeker_id, user_id=user.id):
        raise ForbiddenError("Not your inspection")
    if quote.status != "awaiting_student":
        raise ConflictError("Quote is not awaiting response")
    if quote.expires_at and quote.expires_at < datetime.now(timezone.utc):
        raise ConflictError("Quote has expired")

    action = action.lower().strip()
    now = datetime.now(timezone.utc)
    if action == "accept":
        quote.status = "accepted"
        quote.accepted_at = now
        quote.responded_at = now
        inspection.status = "payment_pending"
        inspection.fee_total = quote.total_payable
        inspection.scheduled_at = quote.scheduled_at
    elif action == "decline":
        quote.status = "declined"
        quote.responded_at = now
        inspection.status = "declined"
        inspection.chat_unlocked = False
        inspection.payout_status = "not_applicable"
    else:
        raise ValidationAppError("action must be accept or decline")
    db.add(
        Notification(
            user_id=inspection.inspector_id,
            title="Quote accepted" if action == "accept" else "Quote declined",
            body=f"The seeker responded to your inspection quote with: {action}.",
            kind="inspection",
            link="/inspections",
        )
    )
    await db.flush()
    return quote


async def mark_quote_paid_mock(
    db: AsyncSession,
    *,
    user: User,
    quote_id: str,
    idempotency_key: str,
) -> Payment:
    """
    Marks payment captured in development when no provider is configured.
    Production must verify provider webhooks — never trust client alone.
    """
    quote = await db.get(InspectionQuote, quote_id)
    if not quote:
        raise NotFoundError("Quote not found")
    inspection = await db.get(Inspection, quote.inspection_id)
    if not inspection:
        raise NotFoundError("Inspection not found")
    if not can_act_on_inspection_as_client(role=user.role, seeker_id=inspection.seeker_id, user_id=user.id):
        raise ForbiddenError("Not your inspection")
    if quote.status not in {"accepted", "payment_pending"}:
        raise ConflictError("Quote is not payable")

    existing = await db.execute(select(Payment).where(Payment.idempotency_key == idempotency_key))
    prior = existing.scalar_one_or_none()
    if prior:
        return prior

    from app.integrations.payments.factory import get_payment_provider
    from app.services.messaging_service import ensure_inspection_conversation

    provider = get_payment_provider()
    reference = f"insp-{uuid.uuid4()}"
    intent = await provider.create_payment(
        amount=quote.total_payable,
        currency="NGN",
        reference=reference,
        email=user.email,
        metadata={"kind": "inspection", "quote_id": quote.id, "inspection_id": inspection.id},
    )
    verified = await provider.verify_payment(reference=intent.reference)
    if verified.status != "captured":
        raise ConflictError("Payment not completed")

    payment = Payment(
        kind="inspection",
        payer_id=user.id,
        amount=quote.total_payable,
        status="captured",
        provider=provider.name,
        provider_reference=intent.reference,
        idempotency_key=idempotency_key,
        inspection_id=inspection.id,
        property_id=inspection.property_id,
        fanecto_fee=quote.fanecto_share,
        inspector_share=quote.inspector_share,
    )
    db.add(payment)
    await db.flush()  # Generate the payment ID before linking the quote and ledger.
    quote.status = "paid"
    quote.payment_id = payment.id
    inspection.status = "awaiting_property_authorization"
    inspection.chat_unlocked = True
    inspection.paid_at = datetime.now(timezone.utc)
    inspection.fee_total = quote.total_payable
    inspection.property_authorization_status = "pending"
    inspection.payout_status = "pending"
    db.add(
        LedgerEntry(
            entry_type="inspection_payment_captured",
            amount=quote.total_payable,
            payment_id=payment.id,
            inspection_id=inspection.id,
            user_id=user.id,
            note="Held until inspection completed (policy)",
        )
    )
    db.add(
        InspectionAccessAuthorization(
            inspection_id=inspection.id,
            actor_user_id=user.id,
            actor_role=user.role,
            status="pending",
            note="Awaiting landlord or authorized agent",
        )
    )
    await ensure_inspection_conversation(db, inspection=inspection)
    await db.flush()
    return payment


async def decide_access(
    db: AsyncSession,
    *,
    user: User,
    inspection_id: str,
    decision: str,
    note: str | None = None,
    suggested_scheduled_at: datetime | None = None,
) -> Inspection:
    inspection = await db.get(Inspection, inspection_id)
    if not inspection:
        raise NotFoundError("Inspection not found")
    prop = await db.get(Property, inspection.property_id)
    if not prop:
        raise NotFoundError("Property not found")
    if not can_manage_property(
        role=user.role, owner_id=prop.owner_user_id, agent_id=prop.agent_user_id, user_id=user.id
    ):
        raise ForbiddenError("Only landlord or authorized agent can decide access")
    if inspection.status != "awaiting_property_authorization":
        raise ConflictError("Inspection is not awaiting access authorization")

    decision = decision.lower().strip()
    auth = InspectionAccessAuthorization(
        inspection_id=inspection.id,
        actor_user_id=user.id,
        actor_role=user.role,
        status="pending",
        note=note,
        suggested_scheduled_at=suggested_scheduled_at,
    )
    if decision == "approve":
        auth.status = "approved"
        inspection.property_authorization_status = "approved"
        inspection.status = "confirmed"
    elif decision == "decline":
        auth.status = "declined"
        inspection.property_authorization_status = "declined"
        inspection.status = "access_declined"
        # refund path
        if inspection.paid_at:
            pay = await db.execute(select(Payment).where(Payment.inspection_id == inspection.id))
            payment = pay.scalars().first()
            if payment:
                db.add(
                    Refund(
                        payment_id=payment.id,
                        inspection_id=inspection.id,
                        amount=payment.amount,
                        status="initiated",
                        reason="access_declined",
                    )
                )
                inspection.refund_status = "initiated"
                payment.status = "refunded"
    elif decision == "suggest_time":
        auth.status = "reschedule_suggested"
        inspection.property_authorization_status = "reschedule_suggested"
        if not suggested_scheduled_at:
            raise ValidationAppError("suggested_scheduled_at required")
    else:
        raise ValidationAppError("decision must be approve, decline, or suggest_time")
    db.add(auth)
    db.add(
        Notification(
            user_id=inspection.inspector_id,
            title=f"Property access decision: {decision}",
            body="The property owner responded to the inspection access request.",
            kind="inspection",
            link="/inspections",
        )
    )
    if decision == "decline":
        db.add(
            Notification(
                user_id=inspection.seeker_id,
                title="Inspection refunded — access declined",
                body="Property access was declined; your inspection payment is being refunded.",
                kind="inspection",
                link="/inspections",
            )
        )
    await db.flush()
    return inspection


async def submit_report(
    db: AsyncSession,
    *,
    user: User,
    inspection_id: str,
    body: dict,
) -> InspectionReport:
    import json

    inspection = await db.get(Inspection, inspection_id)
    if not inspection:
        raise NotFoundError("Inspection not found")
    if not can_act_on_inspection_as_inspector(role=user.role, inspector_id=inspection.inspector_id, user_id=user.id):
        raise ForbiddenError("Only the assigned inspector can submit a report")
    if inspection.property_authorization_status != "approved" and inspection.status not in {
        "confirmed",
        "scheduled",
        "in_progress",
    }:
        raise ConflictError("Property access not approved")
    existing = await db.execute(select(InspectionReport).where(InspectionReport.inspection_id == inspection_id))
    if existing.scalar_one_or_none():
        raise ConflictError("Report already submitted")

    report = InspectionReport(
        inspection_id=inspection_id,
        inspector_id=user.id,
        body_json=json.dumps(body),
    )
    db.add(report)
    inspection.report_status = "ready"
    inspection.status = "report_ready"
    inspection.completed_at = datetime.now(timezone.utc)
    inspection.payout_status = "eligible"
    db.add(
        Notification(
            user_id=inspection.seeker_id,
            title="Inspection report ready",
            body="The inspector submitted the report for your inspection.",
            kind="inspection",
            link="/inspections",
        )
    )
    await db.flush()
    return report
