"""Admin contact and support replies through the normal messaging inbox."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError, NotFoundError, ValidationAppError
from app.models.messaging import Conversation, ConversationParticipant, Message
from app.models.platform import AuditLog, Notification, SupportTicket
from app.models.user import User
from app.services.admin_display import user_card
from app.services.messaging_service import send_message

SUPPORT_CONTEXT = "support"
SUPPORT_DISPLAY_NAME = "Fanecto Support"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def support_counterpart_card() -> dict:
    return {
        "id": "fanecto-support",
        "display_name": SUPPORT_DISPLAY_NAME,
        "role": "admin",
        "avatar_url": None,
        "created_at": None,
        "fanecto_verified": True,
        "verification_status": "verified",
        "identity_verified": True,
    }


async def admin_ids(db: AsyncSession) -> list[str]:
    return list(await db.scalars(select(User.id).where(User.role == "admin", User.account_status == "active")))


async def add_participant(db: AsyncSession, conversation_id: str, user_id: str) -> None:
    existing = await db.scalar(
        select(ConversationParticipant.id).where(
            ConversationParticipant.conversation_id == conversation_id,
            ConversationParticipant.user_id == user_id,
        )
    )
    if existing:
        return
    db.add(ConversationParticipant(conversation_id=conversation_id, user_id=user_id))
    await db.flush()


async def ensure_admin_support_access(db: AsyncSession, user: User, conversation_id: str) -> bool:
    conv = await db.get(Conversation, conversation_id)
    if conv is None or conv.context != SUPPORT_CONTEXT:
        return False
    if user.role == "admin":
        await add_participant(db, conversation_id, user.id)
        return True
    return False


async def find_support_conversation(db: AsyncSession, user_id: str) -> Conversation | None:
    result = await db.execute(
        select(Conversation)
        .join(ConversationParticipant, ConversationParticipant.conversation_id == Conversation.id)
        .where(Conversation.context == SUPPORT_CONTEXT, ConversationParticipant.user_id == user_id)
        .order_by(Conversation.created_at.asc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def ensure_support_conversation(db: AsyncSession, *, user_id: str, acting_admin: User | None = None) -> Conversation:
    conv = await find_support_conversation(db, user_id)
    created = conv is None
    if conv is None:
        conv = Conversation(context=SUPPORT_CONTEXT, restricted=False)
        db.add(conv)
        await db.flush()
        await add_participant(db, conv.id, user_id)
    for admin_id in await admin_ids(db):
        await add_participant(db, conv.id, admin_id)
    if acting_admin is not None:
        await add_participant(db, conv.id, acting_admin.id)
    if created:
        from app.services.realtime import queue_event

        participant_ids = list(
            await db.scalars(
                select(ConversationParticipant.user_id).where(ConversationParticipant.conversation_id == conv.id)
            )
        )
        queue_event(db, participant_ids, "conversation.updated", {"id": conv.id})
    return conv


async def attach_admin_to_support_inbox(db: AsyncSession, admin: User) -> None:
    conv_ids = list(
        await db.scalars(select(Conversation.id).where(Conversation.context == SUPPORT_CONTEXT))
    )
    for conv_id in conv_ids:
        await add_participant(db, conv_id, admin.id)


async def detach_admin_from_support_inbox(db: AsyncSession, admin_id: str) -> None:
    conv_ids = list(
        await db.scalars(select(Conversation.id).where(Conversation.context == SUPPORT_CONTEXT))
    )
    if not conv_ids:
        return
    rows = (
        await db.scalars(
            select(ConversationParticipant).where(
                ConversationParticipant.conversation_id.in_(conv_ids),
                ConversationParticipant.user_id == admin_id,
            )
        )
    ).all()
    for row in rows:
        await db.delete(row)
    await db.flush()


async def notify_support_message(db: AsyncSession, *, sender: User, conversation_id: str, body: str) -> None:
    participant_ids = list(
        await db.scalars(
            select(ConversationParticipant.user_id).where(ConversationParticipant.conversation_id == conversation_id)
        )
    )
    preview = body.strip()[:180]
    if sender.role == "admin":
        recipients = [uid for uid in participant_ids if uid != sender.id]
        # End users should be notified; other admins already share the inbox.
        users = {
            person.id: person
            for person in (await db.scalars(select(User).where(User.id.in_(recipients)))).all()
        } if recipients else {}
        for uid in recipients:
            person = users.get(uid)
            if person is None or person.role == "admin":
                continue
            db.add(
                Notification(
                    user_id=uid,
                    title="Fanecto Support replied",
                    body=preview,
                    kind="support",
                    link=f"/messages/{conversation_id}",
                )
            )
    else:
        for uid in await admin_ids(db):
            if uid == sender.id:
                continue
            db.add(
                Notification(
                    user_id=uid,
                    title=f"{sender.display_name} replied to Fanecto Support",
                    body=preview,
                    kind="support",
                    link="/admin/support",
                )
            )
    tickets = (
        await db.scalars(select(SupportTicket).where(SupportTicket.conversation_id == conversation_id))
    ).all()
    stamp = utcnow()
    for ticket in tickets:
        ticket.last_reply_at = stamp
    await db.flush()


def serialize_message(msg: Message) -> dict:
    return {
        "id": msg.id,
        "conversation_id": msg.conversation_id,
        "sender_id": msg.sender_id,
        "body": msg.body,
        "kind": msg.kind,
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
    }


async def send_admin_message(
    db: AsyncSession,
    *,
    admin: User,
    user_id: str,
    body: str,
    support_ticket_id: str | None = None,
    dispute_id: str | None = None,
) -> dict:
    if admin.role != "admin":
        raise ForbiddenError("Admin only")
    target = await db.get(User, user_id)
    if target is None:
        raise NotFoundError("User not found")
    text = (body or "").strip()
    if not text:
        raise ValidationAppError("Message body is required")
    ticket = None
    if support_ticket_id:
        ticket = await db.get(SupportTicket, support_ticket_id)
        if ticket is None:
            raise NotFoundError("Support ticket not found")
        if ticket.user_id and ticket.user_id != user_id:
            raise ValidationAppError("Ticket does not belong to this user")
    conv = await ensure_support_conversation(db, user_id=user_id, acting_admin=admin)
    if ticket is not None:
        ticket.conversation_id = conv.id
    msg = await send_message(db, user=admin, conversation_id=conv.id, body=text,
                             case_source="dispute" if dispute_id else "support" if ticket else None,
                             case_id=dispute_id or (ticket.id if ticket else None))
    db.add(AuditLog(actor_id=admin.id, action="user.message", target=user_id, reason=text[:200]))
    await db.flush()
    from app.services.chat_cases import case_cards
    return {"conversation_id": conv.id, "message": {**serialize_message(msg), "case_reference": (await case_cards(db, admin, [msg])).get(msg.id)}}


async def reply_to_ticket(
    db: AsyncSession,
    *,
    admin: User,
    ticket_id: str,
    body: str,
    status: str | None = None,
) -> dict:
    if admin.role != "admin":
        raise ForbiddenError("Admin only")
    ticket = await db.get(SupportTicket, ticket_id, with_for_update=True)
    if ticket is None:
        raise NotFoundError("Support ticket not found")
    if not ticket.user_id:
        raise NotFoundError("Ticket owner is no longer available")
    text = (body or "").strip()
    if not text:
        raise ValidationAppError("Message body is required")
    if status is not None and status not in {"reviewing", "resolved"}:
        raise ValidationAppError("status must be reviewing or resolved")
    conv = await ensure_support_conversation(db, user_id=ticket.user_id, acting_admin=admin)
    ticket.conversation_id = conv.id
    if status:
        ticket.status = status
    msg = await send_message(db, user=admin, conversation_id=conv.id, body=text,
                             case_source="support", case_id=ticket.id)
    db.add(AuditLog(actor_id=admin.id, action="support.reply", target=ticket.id, reason=text[:200]))
    await db.flush()
    owner = await db.get(User, ticket.user_id)
    from app.services.chat_cases import case_cards
    return {
        "conversation_id": conv.id,
        "message": {**serialize_message(msg), "case_reference": (await case_cards(db, admin, [msg])).get(msg.id)},
        "ticket": serialize_ticket(ticket, owner),
    }


def serialize_ticket(ticket: SupportTicket, owner: User | None) -> dict:
    return {
        "id": ticket.id,
        "user": user_card(owner, ticket.user_id) if owner or ticket.user_id else {
            "id": None, "name": "Deleted user", "role": None
        },
        "subject": ticket.subject,
        "category": ticket.category,
        "description": ticket.description,
        "status": ticket.status,
        "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
        "conversation_id": ticket.conversation_id,
        "last_reply_at": ticket.last_reply_at.isoformat() if ticket.last_reply_at else None,
    }


async def list_tickets(
    db: AsyncSession,
    *,
    admin: User,
    status: str = "",
    q: str = "",
    page: int = 0,
) -> dict:
    if admin.role != "admin":
        raise ForbiddenError("Admin only")
    stmt = select(SupportTicket)
    if status:
        stmt = stmt.where(SupportTicket.status == status)
    if q.strip():
        needle = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                SupportTicket.subject.ilike(needle),
                SupportTicket.description.ilike(needle),
                SupportTicket.category.ilike(needle),
                SupportTicket.id.ilike(needle),
            )
        )
    total = int(await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = list(
        (
            await db.scalars(
                stmt.order_by(SupportTicket.created_at.desc(), SupportTicket.id).offset(page * 20).limit(20)
            )
        ).all()
    )
    owner_ids = {row.user_id for row in rows if row.user_id}
    owners = {}
    if owner_ids:
        owners = {person.id: person for person in (await db.scalars(select(User).where(User.id.in_(owner_ids)))).all()}
    return {
        "total": total,
        "page": page,
        "items": [serialize_ticket(row, owners.get(row.user_id) if row.user_id else None) for row in rows],
    }
