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
from app.services.inspection_refunds import captured_inspection_payment, record_full_refund
import uuid

from app.services.realtime import queue_event


async def inspection_audience(db: AsyncSession, inspection: Inspection) -> set[str]:
    ids = {inspection.seeker_id, inspection.inspector_id}
    prop = await db.get(Property, inspection.property_id)
    if prop:
        ids.add(prop.owner_user_id)
        if prop.agent_user_id:
            ids.add(prop.agent_user_id)
    return {uid for uid in ids if uid}


async def queue_inspection_updated(db: AsyncSession, inspection: Inspection) -> None:
    queue_event(
        db,
        await inspection_audience(db, inspection),
        "inspection.updated",
        {
            "id": inspection.id,
            "status": inspection.status,
            "property_id": inspection.property_id,
            "property_authorization_status": inspection.property_authorization_status,
        },
    )


OPEN_INSPECTION_BLOCK = {
    "cancelled",
    "completed",
    "report_ready",
    "settled",
    "declined",
    "access_declined",
}

CANCELLABLE_STATUSES = {
    "requested",
    "payment_pending",
    "paid",
    "awaiting_confirmation",
    "awaiting_property_authorization",
    "confirmed",
    "scheduled",
    "in_progress",
}

PRE_AUTHORIZATION_PAID_STATUSES = {
    "paid",
    "awaiting_confirmation",
    "awaiting_property_authorization",
}

PRE_AUTHORIZATION_ACCESS = {"pending", "reschedule_suggested", "not_required"}

SUGGESTABLE_STATUSES = {
    "awaiting_property_authorization",
    "confirmed",
    "scheduled",
}

PROPERTY_SIDE_ROLES = {"landlord", "agent", "admin"}
RESCHEDULE_PENDING = "pending"
RESCHEDULE_ACCEPTED = "accepted"
RESCHEDULE_NONE = "none"

INSPECTION_LINKS = {
    "agent": "/agent/inspections",
    "landlord": "/landlord/inspections",
    "inspector": "/inspector/inspections",
    "student": "/inspections",
    "seeker": "/inspections",
    "admin": "/inspections",
}


def inspection_link_for_role(role: str | None) -> str:
    return INSPECTION_LINKS.get(role or "", "/inspections")


async def inspection_link_for_user(db: AsyncSession, user_id: str) -> str:
    person = await db.get(User, user_id)
    return inspection_link_for_role(person.role if person else None)


async def add_inspection_notification(
    db: AsyncSession,
    *,
    user_id: str,
    title: str,
    body: str,
) -> None:
    db.add(
        Notification(
            user_id=user_id,
            title=title,
            body=body,
            kind="inspection",
            link=await inspection_link_for_user(db, user_id),
        )
    )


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

    from app.services.inspector_directory import resolve_inspector

    inspector = await resolve_inspector(db, inspector_id)
    if inspector is None:
        raise NotFoundError("Inspector not found")
    inspector_id = inspector.id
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

    # Existing conversations/bookings remain accessible after pausing. Legacy
    # inspectors without a saved schedule may continue during rollout.
    if inspector.inspector_weekly_schedule is not None and inspector.availability_status != "open":
        raise ConflictError("Inspector is not accepting new requests")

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
    await add_inspection_notification(
        db,
        user_id=inspector.id,
        title="New inspection request",
        body="A seeker asked you to inspect a listing. Send a quote with the fee and transport cost.",
    )
    await db.flush()
    from app.services.realtime import queue_event

    audience = {user.id, inspector.id, prop.owner_user_id}
    if prop.agent_user_id:
        audience.add(prop.agent_user_id)
    queue_event(
        db,
        audience,
        "inspection.updated",
        {"id": inspection.id, "status": inspection.status, "property_id": inspection.property_id},
    )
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
    inspection = await db.get(Inspection, inspection_id, with_for_update=True)
    if not inspection:
        raise NotFoundError("Inspection not found")
    if not can_act_on_inspection_as_inspector(role=user.role, inspector_id=inspection.inspector_id, user_id=user.id):
        raise ForbiddenError("Only the assigned inspector can quote")
    if inspection.status not in {"requested", "payment_pending"} or inspection.paid_at:
        raise ConflictError("Inspection is not open for a new quote")

    from app.services.platform_settings import setting

    min_price = int(setting("inspections.min_price", 1000) or 0)
    max_price = int(setting("inspections.max_price", 0) or 0)
    if inspection_fee < min_price:
        raise ValidationAppError(f"inspection_fee must be at least {min_price}")
    if max_price and inspection_fee > max_price:
        raise ValidationAppError(f"inspection_fee must be at most {max_price}")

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
    from sqlalchemy import func
    version = (await db.scalar(select(func.max(InspectionQuote.version)).where(
        InspectionQuote.inspection_id == inspection_id)) or 0) + 1
    for q in open_q.scalars().all():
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
    await add_inspection_notification(
        db,
        user_id=inspection.seeker_id,
        title="Inspection quote received",
        body="An inspector sent a quote for your inspection request.",
    )
    await db.flush()
    await queue_inspection_updated(db, inspection)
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
    await add_inspection_notification(
        db,
        user_id=inspection.inspector_id,
        title="Quote accepted" if action == "accept" else "Quote declined",
        body=f"The seeker responded to your inspection quote with: {action}.",
    )
    await db.flush()
    await queue_inspection_updated(db, inspection)
    return quote


async def decide_access(
    db: AsyncSession,
    *,
    user: User,
    inspection_id: str,
    decision: str,
    note: str | None = None,
    suggested_scheduled_at: datetime | None = None,
) -> Inspection:
    inspection = await db.get(Inspection, inspection_id, with_for_update=True)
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
    payment = None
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
            pay = await db.execute(select(Payment).where(
                Payment.inspection_id == inspection.id, Payment.status == "captured"))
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
                if payment.provider == "mock":
                    payment.status = "refunded"
                    # Local mock is a simulation; no bank funds exist.
                else:
                    payment.status = "refund_pending"
                inspection.payout_status = "not_applicable"
    elif decision == "suggest_time":
        if not suggested_scheduled_at:
            raise ValidationAppError("suggested_scheduled_at required")
        await apply_time_suggestion(
            db,
            inspection=inspection,
            user=user,
            suggested_scheduled_at=suggested_scheduled_at,
            note=note,
            auth=auth,
        )
        return inspection
    else:
        raise ValidationAppError("decision must be approve, decline, or suggest_time")
    if decision == "approve":
        clear_pending_reschedule(inspection)
    db.add(auth)
    await add_inspection_notification(
        db,
        user_id=inspection.inspector_id,
        title=f"Property access decision: {decision}",
        body="The property owner responded to the inspection access request.",
    )
    if decision == "decline":
        await add_inspection_notification(
            db,
            user_id=inspection.seeker_id,
            title=("Inspection refunded — access declined" if payment and payment.provider == "mock" else "Inspection refund requested — access declined"),
            body="Property access was declined; your inspection payment is being refunded.",
        )
        clear_pending_reschedule(inspection)
    elif decision == "approve":
        await add_inspection_notification(
            db,
            user_id=inspection.seeker_id,
            title="Property access approved",
            body="The property owner approved access for your inspection.",
        )
    await db.flush()
    await queue_inspection_updated(db, inspection)
    return inspection


async def submit_report(
    db: AsyncSession,
    *,
    user: User,
    inspection_id: str,
    body: dict,
) -> InspectionReport:
    import json

    inspection = await db.get(Inspection, inspection_id, with_for_update=True)
    if not inspection:
        raise NotFoundError("Inspection not found")
    if not can_act_on_inspection_as_inspector(role=user.role, inspector_id=inspection.inspector_id, user_id=user.id):
        raise ForbiddenError("Only the assigned inspector can submit a report")
    if not inspection.paid_at or inspection.property_authorization_status != "approved" or inspection.status not in {
        "confirmed",
        "scheduled",
        "in_progress",
    }:
        raise ConflictError("A paid, authorized inspection is required before submitting a report")
    existing = await db.execute(select(InspectionReport).where(InspectionReport.inspection_id == inspection_id))
    if existing.scalar_one_or_none():
        raise ConflictError("Report already submitted")

    from app.services.inspection_media import validate_report_media

    body = await validate_report_media(body, inspection.inspector_id)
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
    await add_inspection_notification(
        db,
        user_id=inspection.seeker_id,
        title="Inspection report ready",
        body="The inspector submitted the report for your inspection.",
    )
    await db.flush()
    await queue_inspection_updated(db, inspection)
    return report


def inspection_is_cancelled(inspection: Inspection) -> bool:
    return inspection.status == "cancelled"


def inspection_can_cancel(inspection: Inspection) -> bool:
    return inspection.status in CANCELLABLE_STATUSES and inspection.report_status != "ready"


def inspection_full_refund_if_cancelled(inspection: Inspection) -> bool:
    """Paid inspections still waiting on landlord/property authorization get 100% back."""
    if not inspection.paid_at or inspection.status not in CANCELLABLE_STATUSES:
        return False
    if inspection.property_authorization_status == "approved":
        return False
    from app.services.platform_settings import setting

    if not setting("inspections.cancellation_full_refund_before_authorization", True):
        return False
    return (
        inspection.status in PRE_AUTHORIZATION_PAID_STATUSES
        or inspection.property_authorization_status in PRE_AUTHORIZATION_ACCESS
    )


def cancellation_fields(inspection: Inspection) -> dict:
    cancelled = inspection_is_cancelled(inspection)
    full_refund = inspection_full_refund_if_cancelled(inspection)
    refund_recorded = bool(inspection.refund_status)
    return {
        "cancelled": cancelled,
        "can_cancel": inspection_can_cancel(inspection),
        "full_refund_if_cancelled": full_refund,
        "refund_eligible": full_refund or (cancelled and refund_recorded),
        "refund_amount": inspection.fee_total if (full_refund or (cancelled and refund_recorded)) else 0,
        "cancelled_at": inspection.cancelled_at,
        "cancellation_reason": inspection.cancellation_reason,
    }


async def user_can_cancel_inspection(db: AsyncSession, inspection: Inspection, user: User) -> bool:
    if user.role == "admin":
        return True
    if can_act_on_inspection_as_client(role=user.role, seeker_id=inspection.seeker_id, user_id=user.id):
        return True
    if can_act_on_inspection_as_inspector(role=user.role, inspector_id=inspection.inspector_id, user_id=user.id):
        return True
    prop = await db.get(Property, inspection.property_id)
    return bool(
        prop
        and can_manage_property(
            role=user.role,
            owner_id=prop.owner_user_id,
            agent_id=prop.agent_user_id,
            user_id=user.id,
        )
    )


async def cancel_inspection(
    db: AsyncSession,
    *,
    user: User,
    inspection_id: str,
    reason: str | None = None,
) -> Inspection:
    inspection = await db.get(Inspection, inspection_id, with_for_update=True)
    if not inspection:
        raise NotFoundError("Inspection not found")
    if not await user_can_cancel_inspection(db, inspection, user):
        raise ForbiddenError("Not allowed to cancel this inspection")
    if inspection.status == "cancelled":
        return inspection
    if not inspection_can_cancel(inspection):
        raise ConflictError("This inspection can no longer be cancelled")

    now = datetime.now(timezone.utc)
    refund_due = inspection_full_refund_if_cancelled(inspection)
    inspection.status = "cancelled"
    inspection.cancelled_at = now
    inspection.cancellation_reason = (reason or "").strip() or f"{user.role} cancelled inspection"
    inspection.chat_unlocked = False
    inspection.payout_status = "not_applicable"
    if inspection.property_authorization_status in {"pending", "reschedule_suggested"}:
        inspection.property_authorization_status = "declined"
    clear_pending_reschedule(inspection)

    payment = await captured_inspection_payment(db, inspection.id) if inspection.paid_at else None
    refund = None
    from app.services.platform_settings import setting

    if refund_due and payment and setting("refunds.auto_refund_on_preauth_cancel", True):
        refund = await record_full_refund(
            db,
            inspection=inspection,
            payment=payment,
            reason="cancelled_before_property_authorization",
        )
    elif not inspection.paid_at:
        inspection.refund_status = inspection.refund_status or "not_applicable"

    recipients = {inspection.seeker_id, inspection.inspector_id}
    prop = await db.get(Property, inspection.property_id)
    if prop:
        recipients.add(prop.owner_user_id)
        if prop.agent_user_id:
            recipients.add(prop.agent_user_id)
    recipients.discard(user.id)
    refund_note = (
        " A full refund of the inspection payment has been recorded."
        if refund
        else ""
    )
    for user_id in recipients:
        await add_inspection_notification(
            db,
            user_id=user_id,
            title="Inspection cancelled",
            body=f"The inspection was cancelled.{refund_note}",
        )
    await db.flush()
    await queue_inspection_updated(db, inspection)
    return inspection


def clear_pending_reschedule(inspection: Inspection) -> None:
    if (inspection.reschedule_status or RESCHEDULE_NONE) == RESCHEDULE_PENDING:
        inspection.reschedule_status = RESCHEDULE_NONE


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def split_suggested_datetime(value: datetime | None) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    stamp = _aware(value)
    return stamp.date().isoformat(), stamp.timetz().replace(tzinfo=None).isoformat(timespec="seconds")


def parse_suggested_scheduled_at(
    *,
    suggested_scheduled_at: datetime | None = None,
    suggested_date: str | None = None,
    suggested_time: str | None = None,
) -> datetime:
    if suggested_scheduled_at is not None:
        return _aware(suggested_scheduled_at)
    date_part = (suggested_date or "").strip()
    time_part = (suggested_time or "").strip()
    if not date_part or not time_part:
        raise ValidationAppError("suggested_scheduled_at or suggested_date and suggested_time required")
    try:
        if len(time_part) == 5:
            time_part = f"{time_part}:00"
        parsed = datetime.fromisoformat(f"{date_part}T{time_part}")
    except ValueError as exc:
        raise ValidationAppError("suggested_date and suggested_time must be ISO date and time") from exc
    return _aware(parsed)


async def inspection_actor_role(db: AsyncSession, inspection: Inspection, user: User) -> str | None:
    if user.role == "admin":
        return "admin"
    if can_act_on_inspection_as_client(role=user.role, seeker_id=inspection.seeker_id, user_id=user.id):
        return user.role
    if can_act_on_inspection_as_inspector(role=user.role, inspector_id=inspection.inspector_id, user_id=user.id):
        return "inspector"
    prop = await db.get(Property, inspection.property_id)
    if prop and can_manage_property(
        role=user.role,
        owner_id=prop.owner_user_id,
        agent_id=prop.agent_user_id,
        user_id=user.id,
    ):
        return user.role
    return None


def inspection_can_suggest_time(inspection: Inspection, actor_role: str | None) -> bool:
    from app.services.platform_settings import setting

    if not setting("inspections.reschedule_allowed", True):
        return False
    if not actor_role or not inspection.paid_at:
        return False
    if inspection.status not in SUGGESTABLE_STATUSES:
        return False
    if inspection.report_status == "ready":
        return False
    return True


def inspection_can_accept_suggested_time(
    inspection: Inspection, actor_role: str | None, user_id: str | None
) -> bool:
    if not actor_role or not user_id:
        return False
    if (inspection.reschedule_status or RESCHEDULE_NONE) != RESCHEDULE_PENDING:
        return False
    if not inspection.suggested_scheduled_at:
        return False
    if inspection.status not in SUGGESTABLE_STATUSES:
        return False
    if inspection.suggested_by_user_id and inspection.suggested_by_user_id == user_id:
        return False
    suggested_by = inspection.suggested_by_role or ""
    if suggested_by in PROPERTY_SIDE_ROLES:
        return actor_role in {"inspector", "student", "seeker"}
    if actor_role in PROPERTY_SIDE_ROLES:
        return True
    if suggested_by == "inspector":
        return actor_role in {"student", "seeker"}
    if suggested_by in {"student", "seeker"}:
        return actor_role == "inspector"
    return actor_role != suggested_by


def reschedule_fields(
    inspection: Inspection, *, actor_role: str | None = None, user_id: str | None = None
) -> dict:
    suggested_at = inspection.suggested_scheduled_at
    status = inspection.reschedule_status or RESCHEDULE_NONE
    if (
        suggested_at is None
        and inspection.property_authorization_status == "reschedule_suggested"
        and status == RESCHEDULE_NONE
    ):
        status = RESCHEDULE_PENDING
    suggested_date, suggested_time = split_suggested_datetime(suggested_at)
    pending = status == RESCHEDULE_PENDING and suggested_at is not None
    can_accept = False
    if pending:
        can_accept = inspection_can_accept_suggested_time(inspection, actor_role, user_id)
        if (
            not can_accept
            and inspection.reschedule_status != RESCHEDULE_PENDING
            and actor_role in {"inspector", "student", "seeker"}
        ):
            can_accept = True
    return {
        "suggested_scheduled_at": suggested_at,
        "suggested_date": suggested_date,
        "suggested_time": suggested_time,
        "suggested_by_user_id": inspection.suggested_by_user_id,
        "suggested_by_role": inspection.suggested_by_role,
        "suggested_note": inspection.suggested_note,
        "reschedule_status": status,
        "can_suggest_time": inspection_can_suggest_time(inspection, actor_role),
        "can_accept_suggested_time": can_accept,
    }


async def _notify_inspection_participants(
    db: AsyncSession,
    inspection: Inspection,
    *,
    actor_id: str,
    title: str,
    body: str,
) -> None:
    recipients = await inspection_audience(db, inspection)
    recipients.discard(actor_id)
    for recipient_id in recipients:
        await add_inspection_notification(
            db,
            user_id=recipient_id,
            title=title,
            body=body,
        )


async def apply_time_suggestion(
    db: AsyncSession,
    *,
    inspection: Inspection,
    user: User,
    suggested_scheduled_at: datetime,
    note: str | None = None,
    auth: InspectionAccessAuthorization | None = None,
) -> Inspection:
    actor_role = await inspection_actor_role(db, inspection, user)
    if not actor_role:
        raise ForbiddenError("Not allowed to suggest a time for this inspection")
    if not inspection_can_suggest_time(inspection, actor_role):
        raise ConflictError("This inspection is not open for a time suggestion")

    stamp = _aware(suggested_scheduled_at)
    cleaned_note = (note or "").strip() or None
    inspection.suggested_scheduled_at = stamp
    inspection.suggested_by_user_id = user.id
    inspection.suggested_by_role = actor_role
    inspection.suggested_note = cleaned_note
    inspection.reschedule_status = RESCHEDULE_PENDING
    if inspection.status == "awaiting_property_authorization":
        inspection.property_authorization_status = "reschedule_suggested"

    if auth is None:
        auth = InspectionAccessAuthorization(
            inspection_id=inspection.id,
            actor_user_id=user.id,
            actor_role=actor_role,
            status="reschedule_suggested",
            note=cleaned_note,
            suggested_scheduled_at=stamp,
        )
    else:
        auth.status = "reschedule_suggested"
        auth.note = cleaned_note
        auth.suggested_scheduled_at = stamp
    db.add(auth)

    await _notify_inspection_participants(
        db,
        inspection,
        actor_id=user.id,
        title="Inspection time suggested",
        body=f"A new inspection time was suggested: {stamp.isoformat()}.",
    )
    await db.flush()
    await queue_inspection_updated(db, inspection)
    return inspection


async def suggest_inspection_time(
    db: AsyncSession,
    *,
    user: User,
    inspection_id: str,
    suggested_scheduled_at: datetime,
    note: str | None = None,
) -> Inspection:
    inspection = await db.get(Inspection, inspection_id, with_for_update=True)
    if not inspection:
        raise NotFoundError("Inspection not found")
    return await apply_time_suggestion(
        db,
        inspection=inspection,
        user=user,
        suggested_scheduled_at=suggested_scheduled_at,
        note=note,
    )


async def hydrate_legacy_suggestion(db: AsyncSession, inspection: Inspection) -> None:
    if inspection.suggested_scheduled_at is not None:
        return
    if inspection.property_authorization_status != "reschedule_suggested":
        return
    row = await db.scalar(
        select(InspectionAccessAuthorization)
        .where(
            InspectionAccessAuthorization.inspection_id == inspection.id,
            InspectionAccessAuthorization.suggested_scheduled_at.is_not(None),
        )
        .order_by(InspectionAccessAuthorization.created_at.desc())
        .limit(1)
    )
    if row is None:
        return
    inspection.suggested_scheduled_at = row.suggested_scheduled_at
    inspection.suggested_by_user_id = inspection.suggested_by_user_id or row.actor_user_id
    inspection.suggested_by_role = inspection.suggested_by_role or row.actor_role
    inspection.suggested_note = inspection.suggested_note or row.note
    if (inspection.reschedule_status or RESCHEDULE_NONE) == RESCHEDULE_NONE:
        inspection.reschedule_status = RESCHEDULE_PENDING


async def accept_suggested_time(
    db: AsyncSession,
    *,
    user: User,
    inspection_id: str,
) -> Inspection:
    inspection = await db.get(Inspection, inspection_id, with_for_update=True)
    if not inspection:
        raise NotFoundError("Inspection not found")
    await hydrate_legacy_suggestion(db, inspection)
    actor_role = await inspection_actor_role(db, inspection, user)
    if not actor_role:
        raise ForbiddenError("Not allowed to accept a suggested time for this inspection")
    if (
        inspection.suggested_scheduled_at
        and inspection.property_authorization_status == "reschedule_suggested"
        and (inspection.reschedule_status or RESCHEDULE_NONE) == RESCHEDULE_NONE
    ):
        inspection.reschedule_status = RESCHEDULE_PENDING
        if not inspection.suggested_by_role:
            inspection.suggested_by_role = "landlord"
    if not inspection_can_accept_suggested_time(inspection, actor_role, user.id):
        raise ConflictError("There is no suggested time waiting for your response")

    suggested_at = inspection.suggested_scheduled_at
    if suggested_at is None:
        raise ConflictError("There is no suggested time waiting for your response")

    inspection.scheduled_at = suggested_at
    inspection.reschedule_status = RESCHEDULE_ACCEPTED
    awaiting_auth = inspection.status == "awaiting_property_authorization" or (
        inspection.property_authorization_status in {"pending", "reschedule_suggested"}
    )
    suggestion_from_property = (inspection.suggested_by_role or "") in PROPERTY_SIDE_ROLES
    acceptor_is_property = actor_role in PROPERTY_SIDE_ROLES
    if awaiting_auth and (suggestion_from_property or acceptor_is_property):
        inspection.property_authorization_status = "approved"
        inspection.status = "confirmed"
        db.add(
            InspectionAccessAuthorization(
                inspection_id=inspection.id,
                actor_user_id=inspection.suggested_by_user_id or user.id,
                actor_role=inspection.suggested_by_role or actor_role,
                status="approved",
                note=inspection.suggested_note or "Suggested inspection time accepted",
                suggested_scheduled_at=suggested_at,
            )
        )

    await _notify_inspection_participants(
        db,
        inspection,
        actor_id=user.id,
        title="Suggested inspection time accepted",
        body=f"The suggested inspection time was accepted: {_aware(suggested_at).isoformat()}.",
    )
    await db.flush()
    await queue_inspection_updated(db, inspection)
    return inspection



