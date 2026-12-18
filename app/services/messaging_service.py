from __future__ import annotations

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from app.models.inspection import Inspection
from app.models.messaging import Conversation, ConversationParticipant, Message
from app.models.property import Property
from app.models.roommate import RoommateConnection
from app.models.user import User
from app.services.property_status import STATUS_DELETED, STATUS_PUBLISHED


async def _user_in_conversation(db: AsyncSession, conversation_id: str, user_id: str) -> bool:
    r = await db.execute(
        select(ConversationParticipant).where(
            ConversationParticipant.conversation_id == conversation_id,
            ConversationParticipant.user_id == user_id,
        )
    )
    return r.scalar_one_or_none() is not None


async def ensure_inspection_conversation(
    db: AsyncSession,
    *,
    inspection: Inspection,
) -> Conversation:
    if inspection.conversation_id:
        conv = await db.get(Conversation, inspection.conversation_id)
        if conv:
            return conv
    conv = Conversation(
        context="inspection",
        property_id=inspection.property_id,
        inspection_id=inspection.id,
        restricted=not inspection.chat_unlocked,
    )
    db.add(conv)
    await db.flush()
    for uid in {inspection.seeker_id, inspection.inspector_id}:
        db.add(ConversationParticipant(conversation_id=conv.id, user_id=uid))
    inspection.conversation_id = conv.id
    await db.flush()
    return conv


async def _find_rental_conversation(
    db: AsyncSession,
    *,
    property_id: str,
    renter_id: str,
    landlord_id: str,
) -> Conversation | None:
    """The rental thread between this renter and landlord for one listing."""
    renter = aliased(ConversationParticipant)
    landlord = aliased(ConversationParticipant)
    result = await db.execute(
        select(Conversation)
        .join(renter, renter.conversation_id == Conversation.id)
        .join(landlord, landlord.conversation_id == Conversation.id)
        .where(
            Conversation.context == "rental",
            Conversation.property_id == property_id,
            renter.user_id == renter_id,
            landlord.user_id == landlord_id,
        )
        .order_by(Conversation.created_at.asc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def open_rental_conversation(
    db: AsyncSession,
    *,
    user: User,
    property_id: str,
    body: str | None = None,
) -> Conversation:
    """Start or return the rental chat for a published listing.

    Inspection and a rent request are not required. The caller must be
    authenticated and must not own the listing. Repeating the call returns
    the same conversation. An optional `body` is stored only when this call
    creates the conversation, so a retry does not duplicate the greeting.
    """
    prop = await db.get(Property, property_id)
    if prop is None or prop.status == STATUS_DELETED or prop.deleted_at is not None:
        raise NotFoundError("Property not found")
    if prop.status != STATUS_PUBLISHED:
        raise ConflictError("Rental chat is only available for a published listing")
    if user.id == prop.owner_user_id:
        raise ForbiddenError("You cannot start a rental chat on your own listing")

    existing = await _find_rental_conversation(
        db,
        property_id=prop.id,
        renter_id=user.id,
        landlord_id=prop.owner_user_id,
    )
    if existing is not None:
        return existing

    conv = Conversation(
        context="rental",
        property_id=prop.id,
        restricted=False,
    )
    db.add(conv)
    await db.flush()
    db.add(ConversationParticipant(conversation_id=conv.id, user_id=user.id))
    db.add(ConversationParticipant(conversation_id=conv.id, user_id=prop.owner_user_id))
    greeting = (body or "").strip()
    if greeting:
        db.add(
            Message(
                conversation_id=conv.id,
                sender_id=user.id,
                body=greeting,
                kind="text",
            )
        )
    await db.flush()
    return conv


async def conversation_views(
    db: AsyncSession, *, user: User, conversations: list[Conversation]
) -> list[dict]:
    """Serialize conversations with this caller's read state.

    Participant ids, the caller's last_read_at, and unread counts are loaded
    in two queries for the whole page (not once per conversation). Unread
    messages are those sent by someone else after last_read_at, or every
    message from someone else when the caller has never marked the thread read.
    """
    if not conversations:
        return []
    conv_ids = [conv.id for conv in conversations]
    participant_rows = await db.execute(
        select(
            ConversationParticipant.conversation_id,
            ConversationParticipant.user_id,
            ConversationParticipant.last_read_at,
            User.display_name,
        ).join(User, User.id == ConversationParticipant.user_id).where(ConversationParticipant.conversation_id.in_(conv_ids))
    )
    participants: dict[str, list[str]] = {}
    last_read: dict[str, object] = {}
    peer_reads: dict[str, dict] = {}
    participant_names: dict[str, dict] = {}
    for conv_id, participant_id, read_at, display_name in participant_rows.all():
        participant_names.setdefault(conv_id, {})[participant_id] = display_name
        participants.setdefault(conv_id, []).append(participant_id)
        if participant_id == user.id:
            last_read[conv_id] = read_at
        else:
            peer_reads.setdefault(conv_id, {})[participant_id] = read_at

    # Join is restricted to the caller's participant row (unique per
    # conversation), so the count is not multiplied by other participants.
    unread_rows = await db.execute(
        select(Message.conversation_id, func.count())
        .join(
            ConversationParticipant,
            and_(
                ConversationParticipant.conversation_id == Message.conversation_id,
                ConversationParticipant.user_id == user.id,
            ),
        )
        .where(
            Message.conversation_id.in_(conv_ids),
            Message.sender_id != user.id,
            or_(
                ConversationParticipant.last_read_at.is_(None),
                Message.created_at > ConversationParticipant.last_read_at,
            ),
        )
        .group_by(Message.conversation_id)
    )
    unread = {conv_id: int(count) for conv_id, count in unread_rows.all()}
    activity_rows = await db.execute(select(Message.conversation_id, func.max(Message.created_at)).where(Message.conversation_id.in_(conv_ids)).group_by(Message.conversation_id))
    activity = dict(activity_rows.all())
    return [
        {
            "id": conv.id,
            "context": conv.context,
            "property_id": conv.property_id,
            "inspection_id": conv.inspection_id,
            "roommate_listing_id": conv.roommate_listing_id,
            "restricted": conv.restricted,
            "created_at": conv.created_at,
            "updated_at": activity.get(conv.id) or conv.created_at,
            "participant_ids": participants.get(conv.id, []),
            "participant_names": participant_names.get(conv.id, {}),
            "unread_count": unread.get(conv.id, 0),
            "last_read_at": last_read.get(conv.id),
            "peer_reads": peer_reads.get(conv.id, {}),
        }
        for conv in conversations
    ]


async def mark_conversation_read(
    db: AsyncSession, *, user: User, conversation_id: str, through_message_id: str | None = None
) -> ConversationParticipant:
    conv = await db.get(Conversation, conversation_id)
    if conv is None:
        raise NotFoundError("Conversation not found")
    result = await db.execute(
        select(ConversationParticipant).where(
            ConversationParticipant.conversation_id == conversation_id,
            ConversationParticipant.user_id == user.id,
        )
    )
    participant = result.scalar_one_or_none()
    if participant is None:
        raise ForbiddenError("Not a participant in this conversation")
    # Same clock as message.created_at (server now()), so the unread comparison
    # stays consistent on SQLite and PostgreSQL.
    stamp = func.now()
    if through_message_id is not None:
        message = await db.get(Message, through_message_id)
        if message is None or message.conversation_id != conversation_id:
            raise ValidationAppError("Message does not belong to this conversation")
        stamp = message.created_at
    await db.execute(
        update(ConversationParticipant)
        .where(ConversationParticipant.id == participant.id)
        .where(or_(ConversationParticipant.last_read_at.is_(None), ConversationParticipant.last_read_at < stamp))
        .values(last_read_at=stamp)
    )
    await db.flush()
    await db.refresh(participant)
    return participant


async def list_conversations(db: AsyncSession, *, user: User) -> list[Conversation]:
    part = await db.execute(
        select(ConversationParticipant.conversation_id).where(ConversationParticipant.user_id == user.id)
    )
    ids = [row[0] for row in part.all()]
    if not ids:
        return []
    result = await db.execute(
        select(Conversation).where(Conversation.id.in_(ids)).order_by(Conversation.created_at.desc())
    )
    return list(result.scalars().all())


async def send_message(
    db: AsyncSession,
    *,
    user: User,
    conversation_id: str,
    body: str,
    kind: str = "text",
) -> Message:
    body = (body or "").strip()
    if not body:
        raise ValidationAppError("Message body is required")
    if not await _user_in_conversation(db, conversation_id, user.id):
        raise ForbiddenError("Not a participant in this conversation")

    conv = await db.get(Conversation, conversation_id)
    if not conv:
        raise NotFoundError("Conversation not found")

    # Inspection gate: chat only after payment unlock
    if conv.context == "inspection" and conv.inspection_id:
        inspection = await db.get(Inspection, conv.inspection_id)
        if inspection and not inspection.chat_unlocked:
            raise ForbiddenError("Chat unlocks after the inspection payment is completed")
        conv.restricted = False if inspection and inspection.chat_unlocked else conv.restricted

    # Roommate gate
    if conv.context == "roommate" and conv.roommate_listing_id:
        conn = await db.execute(
            select(RoommateConnection).where(
                RoommateConnection.listing_id == conv.roommate_listing_id,
                RoommateConnection.conversation_id == conv.id,
            )
        )
        connection = conn.scalar_one_or_none()
        if connection and (not connection.paid or connection.status == "declined" or not connection.chat_unlocked):
            raise ForbiddenError("Roommate chat is only available after paid and accepted connection")

    if conv.restricted:
        raise ForbiddenError("This conversation is restricted")

    msg = Message(
        conversation_id=conversation_id,
        sender_id=user.id,
        body=body,
        kind=kind,
    )
    db.add(msg)
    await db.flush()
    return msg


async def list_messages(
    db: AsyncSession,
    *,
    user: User,
    conversation_id: str,
    limit: int = 50,
) -> list[Message]:
    if not await _user_in_conversation(db, conversation_id, user.id):
        raise ForbiddenError("Not a participant in this conversation")
    result = await db.execute(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(limit)
    )
    return list(reversed(result.scalars().all()))
