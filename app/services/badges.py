"""Fast navbar badge counts for the signed-in user."""
from __future__ import annotations

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inspection import Inspection
from app.models.messaging import ConversationParticipant, Message
from app.models.platform import AgentAgreement, Notification
from app.models.property import Property
from app.models.user import User

STUDENT_ATTENTION = {
    "requested",
    "payment_pending",
    "awaiting_property_authorization",
    "confirmed",
    "scheduled",
    "in_progress",
    "report_ready",
}
INSPECTOR_ATTENTION = {
    "requested",
    "payment_pending",
    "paid",
    "awaiting_property_authorization",
    "confirmed",
    "scheduled",
    "in_progress",
}
MANAGER_ATTENTION = {
    "awaiting_property_authorization",
}
PENDING_RESCHEDULE = "pending"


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
    if user.role not in {"landlord", "agent", "admin"}:
        return 0
    clauses = [
        AgentAgreement.status == "pending",
        AgentAgreement.property_id.is_not(None),
        AgentAgreement.proposer_id.is_not(None),
        AgentAgreement.proposer_id != user.id,
    ]
    if user.role != "admin":
        clauses.append(
            or_(AgentAgreement.landlord_id == user.id, AgentAgreement.agent_id == user.id)
        )
    result = await db.scalar(select(func.count()).where(*clauses))
    return int(result or 0)


async def pending_inspection_count(db: AsyncSession, user: User) -> int:
    pending_reschedule = Inspection.reschedule_status == PENDING_RESCHEDULE
    if user.role in {"student", "seeker"}:
        result = await db.scalar(
            select(func.count()).where(
                Inspection.seeker_id == user.id,
                or_(Inspection.status.in_(STUDENT_ATTENTION), pending_reschedule),
            )
        )
        return int(result or 0)
    if user.role == "inspector":
        result = await db.scalar(
            select(func.count()).where(
                Inspection.inspector_id == user.id,
                or_(Inspection.status.in_(INSPECTOR_ATTENTION), pending_reschedule),
            )
        )
        return int(result or 0)
    if user.role == "landlord":
        result = await db.scalar(
            select(func.count())
            .select_from(Inspection)
            .join(Property, Property.id == Inspection.property_id)
            .where(
                Property.owner_user_id == user.id,
                or_(Inspection.status.in_(MANAGER_ATTENTION), pending_reschedule),
            )
        )
        return int(result or 0)
    if user.role == "agent":
        result = await db.scalar(
            select(func.count())
            .select_from(Inspection)
            .join(Property, Property.id == Inspection.property_id)
            .where(
                Property.agent_user_id == user.id,
                or_(Inspection.status.in_(MANAGER_ATTENTION), pending_reschedule),
            )
        )
        return int(result or 0)
    if user.role == "admin":
        result = await db.scalar(
            select(func.count()).where(
                or_(
                    Inspection.status.in_(MANAGER_ATTENTION | INSPECTOR_ATTENTION),
                    pending_reschedule,
                )
            )
        )
        return int(result or 0)
    return 0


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
    return payload
