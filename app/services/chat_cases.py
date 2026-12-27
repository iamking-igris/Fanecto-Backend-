"""Safe case references for support conversations (no evidence or internal notes)."""
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError, NotFoundError, ValidationAppError
from app.models.messaging import Conversation, ConversationParticipant, Message
from app.models.ops import Dispute
from app.models.platform import SupportTicket
from app.models.user import User


def _dispute_card(row: Dispute, viewer: User) -> dict:
    # A report subject can contain private reporter information. Do not repeat
    # it in the reported user's chat; their case category is sufficient.
    subject = row.subject if viewer.role == "admin" or viewer.id == row.opened_by_id or row.type == "dispute" else row.category.replace("_", " ").capitalize()
    return {"id": row.id, "source": "dispute", "type": row.type,
            "subject": subject, "status": row.status}


def _ticket_card(row: SupportTicket) -> dict:
    return {"id": row.id, "source": "support", "type": "support",
            "subject": row.subject, "status": row.status}


async def _recipient(db: AsyncSession, user: User, conversation_id: str) -> str:
    if user.role != "admin":
        raise ForbiddenError("Only admins can attach a case")
    conv = await db.get(Conversation, conversation_id)
    if not conv or conv.context != "support":
        raise ForbiddenError("Cases can only be attached in support chats")
    recipients = list(await db.scalars(
        select(User.id).join(ConversationParticipant, ConversationParticipant.user_id == User.id)
        .where(ConversationParticipant.conversation_id == conversation_id, User.role != "admin")
    ))
    if len(recipients) != 1:
        raise ForbiddenError("A case requires a single support recipient")
    return recipients[0]


async def available_cases(db: AsyncSession, user: User, conversation_id: str) -> list[dict]:
    recipient = await _recipient(db, user, conversation_id)
    from app.services.dispute_service import sync_legacy_reports
    await sync_legacy_reports(db)
    cases = await db.scalars(select(Dispute).where(or_(
        Dispute.opened_by_id == recipient, Dispute.against_user_id == recipient
    )).order_by(Dispute.updated_at.desc(), Dispute.id).limit(100))
    tickets = await db.scalars(select(SupportTicket).where(
        SupportTicket.user_id == recipient
    ).order_by(SupportTicket.updated_at.desc(), SupportTicket.id).limit(100))
    return [_dispute_card(row, user) for row in cases] + [_ticket_card(row) for row in tickets]


async def validate_case(db: AsyncSession, user: User, conversation_id: str, source: str, case_id: str) -> None:
    recipient = await _recipient(db, user, conversation_id)
    if source == "dispute":
        row = await db.get(Dispute, case_id)
        allowed = row is not None and recipient in {row.opened_by_id, row.against_user_id}
    elif source == "support":
        row = await db.get(SupportTicket, case_id)
        allowed = row is not None and row.user_id == recipient
    else:
        raise ValidationAppError("Invalid case source")
    if not allowed:
        raise NotFoundError("Case not found for this recipient")


async def case_cards(db: AsyncSession, viewer: User, messages: list[Message]) -> dict[str, dict]:
    dispute_ids = {m.case_id for m in messages if m.case_source == "dispute" and m.case_id}
    ticket_ids = {m.case_id for m in messages if m.case_source == "support" and m.case_id}
    disputes = {row.id: row for row in await db.scalars(select(Dispute).where(Dispute.id.in_(dispute_ids)))} if dispute_ids else {}
    tickets = {row.id: row for row in await db.scalars(select(SupportTicket).where(SupportTicket.id.in_(ticket_ids)))} if ticket_ids else {}
    result = {}
    for message in messages:
        if message.case_source == "dispute" and (row := disputes.get(message.case_id)):
            if viewer.role == "admin" or viewer.id in {row.opened_by_id, row.against_user_id}:
                result[message.id] = _dispute_card(row, viewer)
        elif message.case_source == "support" and (ticket := tickets.get(message.case_id)):
            if viewer.role == "admin" or viewer.id == ticket.user_id:
                result[message.id] = _ticket_card(ticket)
    return result
