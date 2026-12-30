from __future__ import annotations

import json


from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from app.integrations.storage.factory import stored_object_url
from app.integrations.storage.purposes import InvalidObjectKey, parse_object_key
from app.models.inspection import Inspection
from app.models.messaging import Conversation, ConversationParticipant, Message, MessageLike, MessageReply, ConversationPin
from app.models.property import Property
from app.models.roommate import RoommateConnection
from app.models.user import User
from app.services.rental_safety import screen
from app.services.property_status import STATUS_DELETED, STATUS_PUBLISHED


async def _user_in_conversation(db: AsyncSession, conversation_id: str, user_id: str) -> bool:
    r = await db.execute(
        select(ConversationParticipant).where(
            ConversationParticipant.conversation_id == conversation_id,
            ConversationParticipant.user_id == user_id,
        )
    )
    return r.scalar_one_or_none() is not None


async def ensure_conversation_access(db: AsyncSession, *, user: User, conversation_id: str) -> bool:
    if await _user_in_conversation(db, conversation_id, user.id):
        return True
    from app.services.admin_support import ensure_admin_support_access

    return await ensure_admin_support_access(db, user, conversation_id)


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


INSPECTOR_CHAT_CONTEXT = "inspection"


async def find_inspector_conversation(
    db: AsyncSession,
    *,
    inspection_id: str,
    manager_id: str,
    inspector_id: str,
) -> Conversation | None:
    """Dedicated landlord/agent ↔ inspector thread for one inspection."""
    manager = aliased(ConversationParticipant)
    inspector = aliased(ConversationParticipant)
    result = await db.execute(
        select(Conversation)
        .join(manager, manager.conversation_id == Conversation.id)
        .join(inspector, inspector.conversation_id == Conversation.id)
        .where(
            Conversation.context == INSPECTOR_CHAT_CONTEXT,
            Conversation.inspection_id == inspection_id,
            manager.user_id == manager_id,
            inspector.user_id == inspector_id,
        )
        .order_by(Conversation.created_at.asc())
    )
    for conv in result.scalars().all():
        participant_ids = set(
            await db.scalars(
                select(ConversationParticipant.user_id).where(
                    ConversationParticipant.conversation_id == conv.id
                )
            )
        )
        if participant_ids == {manager_id, inspector_id}:
            return conv
    return None


async def inspector_conversation_ids_for_viewer(
    db: AsyncSession,
    *,
    inspections: list[Inspection],
    user: User,
    properties: dict[str, Property],
) -> dict[str, str]:
    """Map inspection id → dedicated inspector chat id for this viewer."""
    if not inspections:
        return {}
    inspection_ids = [insp.id for insp in inspections]
    rows = (
        await db.execute(
            select(Conversation, ConversationParticipant.user_id)
            .join(
                ConversationParticipant,
                ConversationParticipant.conversation_id == Conversation.id,
            )
            .where(
                Conversation.context == INSPECTOR_CHAT_CONTEXT,
                Conversation.inspection_id.in_(inspection_ids),
            )
        )
    ).all()
    participants: dict[str, set[str]] = {}
    conversations: dict[str, Conversation] = {}
    for conv, participant_id in rows:
        conversations[conv.id] = conv
        participants.setdefault(conv.id, set()).add(participant_id)

    found: dict[str, str] = {}
    inspections_by_id = {insp.id: insp for insp in inspections}
    for conv_id, member_ids in participants.items():
        conv = conversations[conv_id]
        inspection = inspections_by_id.get(conv.inspection_id or "")
        if inspection is None:
            continue
        if inspection.conversation_id and conv.id == inspection.conversation_id:
            continue
        if inspection.inspector_id not in member_ids or user.id not in member_ids:
            continue
        if inspection.seeker_id in member_ids:
            continue
        prop = properties.get(inspection.property_id)
        manager_ids = set()
        if prop:
            manager_ids.add(prop.owner_user_id)
            if prop.agent_user_id:
                manager_ids.add(prop.agent_user_id)
        if user.role == "inspector":
            if member_ids - {inspection.inspector_id} <= manager_ids or not manager_ids:
                found.setdefault(inspection.id, conv.id)
            continue
        if member_ids == {user.id, inspection.inspector_id}:
            found[inspection.id] = conv.id
    return found


async def open_inspector_conversation(
    db: AsyncSession,
    *,
    user: User,
    inspection: Inspection,
    message: str | None = None,
) -> Conversation:
    """Find or create the landlord/agent ↔ inspector chat for an inspection."""
    from app.core.permissions import can_manage_property
    from app.services.realtime import queue_event

    prop = await db.get(Property, inspection.property_id)
    if not prop:
        raise NotFoundError("Property not found")
    if not can_manage_property(
        role=user.role,
        owner_id=prop.owner_user_id,
        agent_id=prop.agent_user_id,
        user_id=user.id,
    ):
        raise ForbiddenError("Only the landlord or managing agent can message the inspector")
    if user.id == inspection.inspector_id:
        raise ForbiddenError("The inspector cannot open this chat with themselves")
    if not inspection.paid_at or not inspection.chat_unlocked:
        raise ConflictError("Inspector chat unlocks after the inspection payment is completed")
    if inspection.status in {"cancelled", "declined", "access_declined"}:
        raise ConflictError("This inspection chat is closed")

    existing = await find_inspector_conversation(
        db,
        inspection_id=inspection.id,
        manager_id=user.id,
        inspector_id=inspection.inspector_id,
    )
    created = existing is None
    if existing is None:
        conv = Conversation(
            context=INSPECTOR_CHAT_CONTEXT,
            property_id=inspection.property_id,
            inspection_id=inspection.id,
            restricted=False,
        )
        db.add(conv)
        await db.flush()
        db.add(ConversationParticipant(conversation_id=conv.id, user_id=user.id))
        db.add(ConversationParticipant(conversation_id=conv.id, user_id=inspection.inspector_id))
        await db.flush()
    else:
        conv = existing
        conv.restricted = False

    greeting = (message or "").strip()
    if greeting:
        await send_message(db, user=user, conversation_id=conv.id, body=greeting)
    elif created:
        live = await live_chat_fields(db, conversation_id=conv.id)
        queue_event(
            db,
            [user.id, inspection.inspector_id],
            "conversation.updated",
            {"id": conv.id, **live},
        )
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
    if user.id in (prop.owner_user_id, prop.agent_user_id):
        raise ForbiddenError("You cannot start a rental chat on your own listing")

    # New enquiries go to the managing agent on a handed-over listing, or to
    # the agent who posted their own listing. Existing threads stay intact.
    from app.services.property_management import inquiry_recipient

    manager_id, _recipient_role = await inquiry_recipient(db, prop)
    existing = await _find_rental_conversation(
        db,
        property_id=prop.id,
        renter_id=user.id,
        landlord_id=manager_id,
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
    db.add(ConversationParticipant(conversation_id=conv.id, user_id=manager_id))
    greeting = (body or "").strip()
    greeting_message = None
    if greeting:
        await db.flush()
        await screen(db, user, conv, greeting)
        greeting_message = Message(
            conversation_id=conv.id,
            sender_id=user.id,
            body=greeting,
            kind="text",
        )
        db.add(greeting_message)
    await db.flush()
    from app.services.realtime import queue_event

    participant_ids = [user.id, manager_id]
    live = await live_chat_fields(
        db, conversation_id=conv.id, sender=user, message=greeting_message
    )
    if greeting_message is not None:
        from app.services.push_delivery import queue_message
        await queue_message(db, participant_ids, user.id, conv.id, greeting_message.id)
        queue_event(
            db,
            participant_ids,
            "message.created",
            {
                "id": greeting_message.id,
                "conversation_id": conv.id,
                "sender_id": user.id,
                "kind": greeting_message.kind,
                **live,
            },
        )
    queue_event(db, participant_ids, "conversation.updated", {"id": conv.id, **live})
    return conv


def _participant_avatar(user_id: str, key: str | None) -> str | None:
    if not key:
        return None
    try:
        parsed = parse_object_key(key)
    except InvalidObjectKey:
        return None
    if parsed.owner_id != user_id or parsed.purpose != "avatar":
        return None
    return stored_object_url(parsed.key)


def chat_user_payload(
    *,
    user_id: str,
    display_name: str,
    role: str,
    avatar_object_key: str | None,
    created_at,
    verification_status: str | None,
    fanecto_verified: bool | None,
) -> dict:
    """Public chat identity, including independent Fanecto and identity flags."""
    status = verification_status or "unverified"
    return {
        "id": user_id,
        "display_name": display_name,
        "role": role,
        "avatar_url": _participant_avatar(user_id, avatar_object_key),
        "created_at": created_at,
        "fanecto_verified": bool(fanecto_verified),
        "verification_status": status,
        "identity_verified": status == "verified",
    }


def chat_user_from_model(person: User) -> dict:
    return chat_user_payload(
        user_id=person.id,
        display_name=person.display_name,
        role=person.role,
        avatar_object_key=person.avatar_object_key,
        created_at=person.created_at,
        verification_status=person.verification_status,
        fanecto_verified=person.fanecto_verified,
    )


def json_safe_chat_user(card: dict | None) -> dict | None:
    if card is None:
        return None
    payload = dict(card)
    created = payload.get("created_at")
    if hasattr(created, "isoformat"):
        payload["created_at"] = created.isoformat()
    return payload


def json_safe_message_preview(preview: dict | None) -> dict | None:
    if preview is None:
        return None
    payload = dict(preview)
    if "sender" in payload:
        payload["sender"] = json_safe_chat_user(payload.get("sender"))
        payload["author"] = json_safe_chat_user(payload.get("author") or payload.get("sender"))
    return payload


async def load_chat_users(db: AsyncSession, user_ids) -> dict[str, dict]:
    ids = [uid for uid in dict.fromkeys(user_ids) if uid]
    if not ids:
        return {}
    rows = await db.scalars(select(User).where(User.id.in_(ids)))
    return {person.id: chat_user_from_model(person) for person in rows}


async def conversation_participant_cards(db: AsyncSession, conversation_id: str) -> list[dict]:
    rows = await db.scalars(
        select(User)
        .join(ConversationParticipant, ConversationParticipant.user_id == User.id)
        .where(ConversationParticipant.conversation_id == conversation_id)
        .order_by(User.id)
    )
    return [chat_user_from_model(person) for person in rows]


def attach_sender(preview: dict, sender: dict | None) -> dict:
    payload = dict(preview)
    payload["sender"] = sender
    payload["author"] = sender
    return payload


async def last_messages_for(db: AsyncSession, conv_ids: list[str]) -> dict[str, Message]:
    if not conv_ids:
        return {}
    stamp = (
        select(
            Message.conversation_id.label("conversation_id"),
            func.max(Message.created_at).label("created_at"),
        )
        .where(Message.conversation_id.in_(conv_ids))
        .group_by(Message.conversation_id)
        .subquery()
    )
    rows = (
        await db.scalars(
            select(Message).join(
                stamp,
                and_(
                    Message.conversation_id == stamp.c.conversation_id,
                    Message.created_at == stamp.c.created_at,
                ),
            )
        )
    ).all()
    latest: dict[str, Message] = {}
    for message in rows:
        current = latest.get(message.conversation_id)
        if current is None or message.id > current.id:
            latest[message.conversation_id] = message
    return latest


async def live_chat_fields(
    db: AsyncSession,
    *,
    conversation_id: str,
    sender: User | None = None,
    message: Message | None = None,
) -> dict:
    """Participant and sender cards for a WebSocket chat event."""
    cards = await conversation_participant_cards(db, conversation_id)
    by_id = {card["id"]: card for card in cards}
    sender_card = None
    if sender is not None:
        sender_card = by_id.get(sender.id) or chat_user_from_model(sender)
    elif message is not None:
        sender_card = by_id.get(message.sender_id)
        if sender_card is None:
            loaded = await load_chat_users(db, [message.sender_id])
            sender_card = loaded.get(message.sender_id)
    if message is None:
        latest = await last_messages_for(db, [conversation_id])
        message = latest.get(conversation_id)
        if message is not None and sender_card is None:
            sender_card = by_id.get(message.sender_id)
            if sender_card is None:
                loaded = await load_chat_users(db, [message.sender_id])
                sender_card = loaded.get(message.sender_id)
    payload = {
        "participants": [json_safe_chat_user(card) for card in cards],
    }
    if sender_card is not None:
        safe_sender = json_safe_chat_user(sender_card)
        payload["sender"] = safe_sender
        payload["author"] = safe_sender
    if message is not None:
        last_sender = sender_card or by_id.get(message.sender_id)
        payload["last_message"] = json_safe_message_preview(
            attach_sender(message_preview(message), last_sender)
        )
        payload["last_message_id"] = message.id
    return payload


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
            User.role,
            User.avatar_object_key,
            User.created_at,
            User.verification_status,
            User.fanecto_verified,
        ).join(User, User.id == ConversationParticipant.user_id).where(ConversationParticipant.conversation_id.in_(conv_ids))
    )
    participants: dict[str, list[str]] = {}
    last_read: dict[str, object] = {}
    peer_reads: dict[str, dict] = {}
    participant_names: dict[str, dict] = {}
    participant_profiles: dict[str, dict] = {}
    participant_cards: dict[str, list[dict]] = {}
    users_by_id: dict[str, dict] = {}
    for row in participant_rows:
        conv_id, participant_id, read_at, display_name = row[:4]
        card = chat_user_payload(
            user_id=participant_id,
            display_name=display_name,
            role=row.role,
            avatar_object_key=row.avatar_object_key,
            created_at=row.created_at,
            verification_status=row.verification_status,
            fanecto_verified=row.fanecto_verified,
        )
        users_by_id[participant_id] = card
        participant_cards.setdefault(conv_id, []).append(card)
        participant_profiles.setdefault(conv_id, {})[participant_id] = {
            "role": card["role"],
            "avatar_url": card["avatar_url"],
            "created_at": card["created_at"],
            "identity_verified": card["identity_verified"],
            "fanecto_verified": card["fanecto_verified"],
            "verification_status": card["verification_status"],
        }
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
    latest = await last_messages_for(db, conv_ids)
    pins = await db.execute(select(ConversationPin.conversation_id, Message).join(Message, Message.id == ConversationPin.message_id).where(ConversationPin.conversation_id.in_(conv_ids), Message.conversation_id == ConversationPin.conversation_id))
    pinned_rows = list(pins.all())
    missing_senders = {
        message.sender_id
        for message in [*latest.values(), *(row[1] for row in pinned_rows)]
        if message.sender_id not in users_by_id
    }
    if missing_senders:
        users_by_id.update(await load_chat_users(db, missing_senders))
    pinned = {
        cid: attach_sender(message_preview(message), users_by_id.get(message.sender_id))
        for cid, message in pinned_rows
    }
    views = []
    for conv in conversations:
        people = participant_cards.get(conv.id, [])
        others = [person for person in people if person["id"] != user.id]
        counterpart = others[0] if len(others) == 1 else None
        names = dict(participant_names.get(conv.id, {}))
        if conv.context == "support":
            from app.services.admin_support import SUPPORT_DISPLAY_NAME, support_counterpart_card

            if user.role == "admin":
                counterpart = next((person for person in others if person.get("role") != "admin"), counterpart)
            else:
                support_card = support_counterpart_card()
                counterpart = support_card
                for person in people:
                    if person["id"] != user.id:
                        names[person["id"]] = SUPPORT_DISPLAY_NAME
                        person["display_name"] = SUPPORT_DISPLAY_NAME
        last = latest.get(conv.id)
        last_payload = None
        if last is not None:
            last_payload = attach_sender(message_preview(last), users_by_id.get(last.sender_id))
        views.append(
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
                "participants": people,
                "participant_profiles": participant_profiles.get(conv.id, {}),
                "participant_names": names,
                "counterpart": counterpart,
                "other_user": counterpart,
                "unread_count": unread.get(conv.id, 0),
                "last_read_at": last_read.get(conv.id),
                "peer_reads": peer_reads.get(conv.id, {}),
                "pinned_message": pinned.get(conv.id),
                "last_message": last_payload,
            }
        )
    return views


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
        if not await ensure_conversation_access(db, user=user, conversation_id=conversation_id):
            raise ForbiddenError("Not a participant in this conversation")
        participant = await db.scalar(
            select(ConversationParticipant).where(
                ConversationParticipant.conversation_id == conversation_id,
                ConversationParticipant.user_id == user.id,
            )
        )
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
    from app.services.realtime import queue_badge_refresh, queue_event

    live = await live_chat_fields(db, conversation_id=conversation_id)
    queue_event(
        db,
        [user.id],
        "conversation.updated",
        {
            "id": conversation_id,
            "last_read_at": participant.last_read_at.isoformat() if participant.last_read_at else None,
            **live,
        },
    )
    queue_badge_refresh(db, [user.id])
    return participant


async def list_conversations(db: AsyncSession, *, user: User) -> list[Conversation]:
    part = await db.execute(
        select(ConversationParticipant.conversation_id).where(ConversationParticipant.user_id == user.id)
    )
    ids = {row[0] for row in part.all()}
    if user.role == "admin":
        support_ids = await db.scalars(select(Conversation.id).where(Conversation.context == "support"))
        ids.update(support_ids.all())
        from app.services.admin_support import add_participant

        for conv_id in ids:
            conv = await db.get(Conversation, conv_id)
            if conv is not None and conv.context == "support":
                await add_participant(db, conv_id, user.id)
    if not ids:
        return []
    result = await db.execute(
        select(Conversation).where(Conversation.id.in_(ids)).order_by(Conversation.created_at.desc())
    )
    return list(result.scalars().all())


async def require_open_conversation(db: AsyncSession, *, user: User, conversation_id: str) -> Conversation:
    if not await ensure_conversation_access(db, user=user, conversation_id=conversation_id):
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
        if not connection or not connection.paid or connection.status != "accepted" or not connection.chat_unlocked:
            raise ForbiddenError("Roommate chat is only available after paid and accepted connection")

    if conv.restricted:
        raise ForbiddenError("This conversation is restricted")

    return conv


async def send_message(db: AsyncSession, *, user: User, conversation_id: str, body: str, kind: str = "text", reply_to_id: str | None = None, case_source: str | None = None, case_id: str | None = None) -> Message:
    body = (body or "").strip()
    if not body:
        raise ValidationAppError("Message body is required")
    conv = await require_open_conversation(db, user=user, conversation_id=conversation_id)
    if case_source or case_id:
        if not case_source or not case_id:
            raise ValidationAppError("Both case source and ID are required")
        from app.services.chat_cases import validate_case
        await validate_case(db, user, conversation_id, case_source, case_id)
    if reply_to_id:
        await require_message(db, conversation_id, reply_to_id)
    if kind == "attachment":
        payload = json.loads(body)
        await screen(db, user, conv, payload["body"], payload["attachments"])
        body = json.dumps(payload)
    else:
        await screen(db, user, conv, body)
    msg = Message(
        conversation_id=conversation_id,
        sender_id=user.id,
        body=body,
        kind=kind,
        case_source=case_source,
        case_id=case_id,
    )
    db.add(msg)
    await db.flush()
    if reply_to_id:
        db.add(MessageReply(message_id=msg.id, reply_to_id=reply_to_id))
        await db.flush()
    participant_ids = list(
        await db.scalars(
            select(ConversationParticipant.user_id).where(
                ConversationParticipant.conversation_id == conversation_id
            )
        )
    )
    from app.services.realtime import queue_event

    live = await live_chat_fields(
        db, conversation_id=conversation_id, sender=user, message=msg
    )
    payload = {
        "id": msg.id,
        "conversation_id": conversation_id,
        "sender_id": user.id,
        "kind": msg.kind,
        **live,
    }
    from app.services.push_delivery import queue_message
    await queue_message(db, participant_ids, user.id, conversation_id, msg.id)
    queue_event(db, participant_ids, "message.created", payload)
    queue_event(
        db,
        participant_ids,
        "conversation.updated",
        {"id": conversation_id, **live},
    )
    if conv.context == "support":
        from app.services.admin_support import notify_support_message

        preview = body
        if kind == "attachment":
            preview = json.loads(body).get("body") or "Attachment"
        await notify_support_message(db, sender=user, conversation_id=conversation_id, body=preview)
    return msg


async def list_messages(
    db: AsyncSession,
    *,
    user: User,
    conversation_id: str,
    limit: int = 50,
) -> list[Message]:
    if not await ensure_conversation_access(db, user=user, conversation_id=conversation_id):
        raise ForbiddenError("Not a participant in this conversation")
    result = await db.execute(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(limit)
    )
    return list(reversed(result.scalars().all()))


def message_preview(message: Message) -> dict:
    body = message.body
    if message.kind == "attachment":
        payload = json.loads(body)
        body = payload.get("body") or ("Voice note" if any(a.get("mime_type", "").startswith("audio/") for a in payload.get("attachments", [])) else "Attachment")
    return {"id": message.id, "sender_id": message.sender_id, "body": body[:200], "kind": message.kind}


async def require_message(db: AsyncSession, conversation_id: str, message_id: str) -> Message:
    msg = await db.get(Message, message_id)
    if msg is None or msg.conversation_id != conversation_id or msg.kind not in {"text", "attachment"}:
        raise NotFoundError("Message not found")
    return msg


async def message_metadata(db: AsyncSession, *, user: User, messages: list[Message]) -> dict:
    if not messages:
        return {}
    ids = [m.id for m in messages]
    likes = await db.execute(select(MessageLike.message_id, func.count(), func.sum(
        case((MessageLike.user_id == user.id, 1), else_=0)
    )).where(MessageLike.message_id.in_(ids)).group_by(MessageLike.message_id))
    metadata = {mid: {"like_count": count, "liked_by_me": bool(mine)} for mid, count, mine in likes.all()}
    replies = await db.execute(select(MessageReply.message_id, Message).join(Message, Message.id == MessageReply.reply_to_id).where(MessageReply.message_id.in_(ids)))
    reply_rows = list(replies.all())
    senders = await load_chat_users(
        db,
        [message.sender_id for message in messages] + [target.sender_id for _, target in reply_rows],
    )
    for mid, target in reply_rows:
        metadata.setdefault(mid, {})["reply_to"] = attach_sender(
            message_preview(target), senders.get(target.sender_id)
        )
    from app.services.chat_cases import case_cards
    cards = await case_cards(db, user, messages)
    for message in messages:
        metadata.setdefault(message.id, {})
        if message.id in cards:
            metadata[message.id]["case_reference"] = cards[message.id]
        metadata[message.id]["sender"] = senders.get(message.sender_id)
        metadata[message.id]["author"] = senders.get(message.sender_id)
    return metadata


def _insert(db: AsyncSession, model):
    return (sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert)(model)


async def set_message_like(db: AsyncSession, *, user: User, conversation_id: str, message_id: str, liked: bool) -> dict:
    await require_open_conversation(db, user=user, conversation_id=conversation_id)
    msg = await require_message(db, conversation_id, message_id)
    if liked:
        await db.execute(_insert(db, MessageLike).values(message_id=message_id, user_id=user.id).on_conflict_do_nothing(index_elements=["message_id", "user_id"]))
    else:
        await db.execute(delete(MessageLike).where(MessageLike.message_id == message_id, MessageLike.user_id == user.id))
    await db.flush()
    return (await message_metadata(db, user=user, messages=[msg])).get(message_id, {})


async def set_message_pin(db: AsyncSession, *, user: User, conversation_id: str, message_id: str, pinned: bool) -> dict | None:
    await require_open_conversation(db, user=user, conversation_id=conversation_id)
    msg = await require_message(db, conversation_id, message_id)
    if pinned:
        await db.execute(_insert(db, ConversationPin).values(conversation_id=conversation_id, message_id=message_id, pinned_by_id=user.id).on_conflict_do_update(index_elements=["conversation_id"], set_={"message_id": message_id, "pinned_by_id": user.id}))
    else:
        await db.execute(delete(ConversationPin).where(ConversationPin.conversation_id == conversation_id, ConversationPin.message_id == message_id))
    await db.flush()
    result = await db.execute(select(Message).join(ConversationPin, ConversationPin.message_id == Message.id).where(ConversationPin.conversation_id == conversation_id, Message.conversation_id == conversation_id))
    current = result.scalar_one_or_none()
    if current is None:
        return None
    senders = await load_chat_users(db, [current.sender_id])
    return attach_sender(message_preview(current), senders.get(current.sender_id))
