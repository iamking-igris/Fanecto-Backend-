"""Fast navbar badge counts for the signed-in user."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inspection import Inspection, InspectionQuote
from app.models.messaging import ConversationParticipant, Message
from app.models.platform import AgentAgreement, Notification, SupportTicket
from app.models.property import Property
from app.models.user import User

async def unread_message_count(db: AsyncSession, user_id: str) -> int:
    result = await db.scalar(
        select(func.count())
        .select_from(Message)
        .join(
            ConversationParticipant,
            and_(
                ConversationParticipant.conversation_id == Message.conversation_id,
                ConversationParticipant.user_id == user_id,
            ),
        )
        .where(
            Message.sender_id != user_id,
            or_(
                ConversationParticipant.last_read_at.is_(None),
                Message.created_at > ConversationParticipant.last_read_at,
            ),
        )
    )
    return int(result or 0)


async def unread_notification_count(db: AsyncSession, user_id: str) -> int:
    result = await db.scalar(
        select(func.count()).where(
            Notification.user_id == user_id,
            Notification.read.is_(False),
        )
    )
    return int(result or 0)


async def pending_agreement_count(db: AsyncSession, user: User) -> int:
    if user.role not in {"landlord", "agent"}:
        return 0
    clauses = [
        AgentAgreement.status == "pending",
        AgentAgreement.property_id.is_not(None),
        AgentAgreement.proposer_id.is_not(None),
        AgentAgreement.proposer_id != user.id,
    ]
    clauses.append(
        or_(AgentAgreement.landlord_id == user.id, AgentAgreement.agent_id == user.id)
    )
    result = await db.scalar(select(func.count()).where(*clauses))
    return int(result or 0)


async def pending_inspection_count(db: AsyncSession, user: User) -> int:
    # Only count jobs with an available next action for the viewer.
    # Admin inspection and agreement pages are oversight, not work queues.
    from app.services.inspection_service import SUGGESTABLE_STATUSES

    if user.role not in {"student", "seeker", "inspector", "landlord", "agent"}:
        return 0

    role = user.role
    if role in {"student", "seeker"}:
        sender_roles = ("landlord", "agent", "admin", "inspector")
    elif role == "inspector":
        sender_roles = ("landlord", "agent", "admin", "student", "seeker")
    else:
        sender_roles = ("student", "seeker", "inspector")

    reschedule = and_(
        Inspection.status.in_(SUGGESTABLE_STATUSES),
        Inspection.suggested_scheduled_at.is_not(None),
        or_(
            Inspection.reschedule_status == "pending",
            and_(Inspection.reschedule_status == "none",
                 Inspection.property_authorization_status == "reschedule_suggested"),
        ),
        or_(Inspection.suggested_by_user_id.is_(None), Inspection.suggested_by_user_id != user.id),
        or_(Inspection.suggested_by_role.in_(sender_roles), Inspection.suggested_by_role.is_(None)),
    )
    stmt = select(func.count()).select_from(Inspection)
    if role in {"student", "seeker"}:
        actionable_quote = select(InspectionQuote.id).where(
            InspectionQuote.inspection_id == Inspection.id,
            InspectionQuote.status.in_(("awaiting_student", "accepted")),
            or_(InspectionQuote.expires_at.is_(None),
                InspectionQuote.expires_at > datetime.now(timezone.utc)),
        ).exists()
        attention = or_(
            and_(Inspection.status == "payment_pending", actionable_quote),
            reschedule,
        )
        stmt = stmt.where(Inspection.seeker_id == user.id, attention)
    elif role == "inspector":
        attention = or_(
            Inspection.status.in_(("requested", "confirmed", "scheduled", "in_progress")),
            reschedule,
        )
        stmt = stmt.where(Inspection.inspector_id == user.id, attention)
    else:
        # Access approval remains pending until a manager acts, not while their
        # own proposed alternative is waiting for another participant.
        attention = or_(
            and_(Inspection.status == "awaiting_property_authorization",
                 Inspection.property_authorization_status == "pending"),
            reschedule,
        )
        manager = Property.owner_user_id if role == "landlord" else Property.agent_user_id
        stmt = stmt.join(Property, Property.id == Inspection.property_id).where(
            manager == user.id, attention,
        )
    return int(await db.scalar(stmt) or 0)


async def badge_summary(db: AsyncSession, user: User) -> dict[str, int]:
    payload = {
        "unread_messages": await unread_message_count(db, user.id),
        "unread_notifications": await unread_notification_count(db, user.id),
        "pending_agreements": await pending_agreement_count(db, user),
        "pending_inspections": await pending_inspection_count(db, user),
    }
    if user.role == "admin":
        from app.services.dispute_service import open_dispute_count

        payload["disputes_open"] = await open_dispute_count(db)
        from app.models.trust import TrustReview
        from app.services.trust import active_review_clause
        payload["identity_pending"] = int(await db.scalar(
            select(func.count()).where(TrustReview.status == "pending", active_review_clause())
        ) or 0)
        payload["support_open"] = int(await db.scalar(
            select(func.count()).where(SupportTicket.status.in_(("submitted", "reviewing")))
        ) or 0)
    return payload
