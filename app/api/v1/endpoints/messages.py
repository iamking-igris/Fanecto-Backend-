import json
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.database.session import get_db
from app.models.user import User
from app.models.messaging import Message
from app.core.exceptions import ForbiddenError, NotFoundError, ValidationAppError
from app.api.v1.endpoints import presence as presence_endpoints
from app.api.v1.endpoints.uploads import _parse_key, _require_owner, _read_stat, _access_payload
from app.integrations.storage.purposes import normalize_content_type
from app.services import messaging_service

router = APIRouter(prefix="/messages", tags=["messages"])


class AttachmentInput(BaseModel):
    object_key: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    duration: int | None = Field(default=None, ge=1, le=600)


class MessageCreate(BaseModel):
    body: str = Field(default="", max_length=5000)
    attachments: list[AttachmentInput] = Field(default_factory=list, max_length=5)
    reply_to_id: str | None = Field(default=None, max_length=36)
    case_source: str | None = Field(default=None, max_length=16)
    case_id: str | None = Field(default=None, max_length=36)


class LikeInput(BaseModel):
    liked: bool


class PinInput(BaseModel):
    pinned: bool


class ChatUser(BaseModel):
    """Public chat identity with independent Fanecto and identity flags."""

    id: str
    display_name: str
    role: str
    avatar_url: str | None = None
    created_at: datetime | None = None
    fanecto_verified: bool
    verification_status: str
    identity_verified: bool = False


class MessagePreview(BaseModel):
    id: str
    sender_id: str
    body: str
    kind: str
    sender: ChatUser | None = None
    author: ChatUser | None = None


class ReadInput(BaseModel):
    through_message_id: str | None = None


class RentalConversationCreate(BaseModel):
    """Open a rental chat on a published listing. Inspection is not required."""

    property_id: str = Field(min_length=1, max_length=36)
    # Stored only when this call creates the conversation.
    body: str | None = Field(default=None, max_length=5000)


class ParticipantProfile(BaseModel):
    """Public chat profile fields. Identity status is independent of Fanecto Verified."""
    role: str
    avatar_url: str | None
    created_at: datetime
    identity_verified: bool
    fanecto_verified: bool
    verification_status: str


class ConversationOut(BaseModel):
    id: str
    context: str
    property_id: str | None
    inspection_id: str | None
    roommate_listing_id: str | None
    restricted: bool
    # Existing conversations.created_at + conversation_participants rows
    # exposed additively (no schema change) so the UI can order conversations
    # and identify the other party.
    created_at: datetime
    updated_at: datetime | None = None
    participant_ids: list[str] = []
    participants: list[ChatUser] = Field(default_factory=list)
    unread_count: int = 0
    last_read_at: datetime | None = None
    peer_reads: dict[str, datetime | None] = Field(default_factory=dict)
    participant_profiles: dict[str, ParticipantProfile] = Field(default_factory=dict)
    participant_names: dict[str, str] = Field(default_factory=dict)
    counterpart: ChatUser | None = None
    other_user: ChatUser | None = None
    pinned_message: MessagePreview | None = None
    last_message: MessagePreview | None = None

    model_config = {"from_attributes": True}


class ConversationReadOut(BaseModel):
    conversation_id: str
    last_read_at: datetime


class MessageOut(BaseModel):
    id: str
    conversation_id: str
    sender_id: str
    body: str
    kind: str
    created_at: object
    attachments: list[dict] = Field(default_factory=list)
    quote_id: str | None = None
    case_reference: dict | None = None
    like_count: int = 0
    liked_by_me: bool = False
    reply_to: MessagePreview | None = None
    sender: ChatUser | None = None
    author: ChatUser | None = None

    model_config = {"from_attributes": True}


def _message_out(msg: Message, metadata: dict | None = None) -> dict:
    payload = json.loads(msg.body) if msg.kind == "attachment" else {"body": msg.body, "attachments": []}
    return {
        "id": msg.id, "conversation_id": msg.conversation_id, "sender_id": msg.sender_id or "",
        "body": payload["body"], "kind": msg.kind, "created_at": msg.created_at,
        "attachments": payload["attachments"], "quote_id": msg.quote_id,
        **(metadata or {}),
    }


async def _conversation_out(db: AsyncSession, conv, user: User) -> dict:
    if conv.created_at is None:
        await db.refresh(conv, attribute_names=["created_at"])
    views = await messaging_service.conversation_views(db, user=user, conversations=[conv])
    return views[0]


@router.get("/conversations", response_model=list[ConversationOut])
async def conversations(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    convs = await messaging_service.list_conversations(db, user=user)
    return await messaging_service.conversation_views(db, user=user, conversations=convs)


@router.post("/conversations", response_model=ConversationOut)
async def open_rental_conversation(
    body: RentalConversationCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Start or return the rental chat for a published listing.

    Any authenticated user who does not own or manage the listing can open
    this. Handed-over listings route the conversation to the managing agent;
    other listings route to the landlord. Calling it again returns the
    existing conversation.
    """
    from app.services.trust import require_identity, require_property, PROVIDERS
    if user.role in PROVIDERS:
        await require_identity(db, user)
    await require_property(db, body.property_id.strip())
    conv = await messaging_service.open_rental_conversation(
        db,
        user=user,
        property_id=body.property_id.strip(),
        body=body.body,
    )
    from app.models.messaging import ConversationParticipant
    from app.services.realtime import queue_event
    from sqlalchemy import select

    participant_ids = list(
        await db.scalars(
            select(ConversationParticipant.user_id).where(
                ConversationParticipant.conversation_id == conv.id
            )
        )
    )
    live = await messaging_service.live_chat_fields(db, conversation_id=conv.id)
    queue_event(db, participant_ids, "conversation.updated", {"id": conv.id, **live})
    return await _conversation_out(db, conv, user)


@router.post("/conversations/{conversation_id}/read", response_model=ConversationReadOut)
async def mark_conversation_read(
    conversation_id: str,
    body: ReadInput | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Mark the caller's place in this thread. Other participants are unchanged."""
    participant = await messaging_service.mark_conversation_read(
        db, user=user, conversation_id=conversation_id,
        through_message_id=body.through_message_id if body else None,
    )
    return {
        "conversation_id": participant.conversation_id,
        "last_read_at": participant.last_read_at,
    }


@router.get("/conversations/{conversation_id}", response_model=list[MessageOut])
async def conversation_messages(
    conversation_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    messages = await messaging_service.list_messages(db, user=user, conversation_id=conversation_id)
    metadata = await messaging_service.message_metadata(db, user=user, messages=messages)
    return [_message_out(msg, metadata.get(msg.id)) for msg in messages]


@router.get("/conversations/{conversation_id}/cases")
async def conversation_cases(
    conversation_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from app.services.chat_cases import available_cases
    return await available_cases(db, user, conversation_id)


@router.post("/conversations/{conversation_id}", response_model=MessageOut)
async def post_message(
    conversation_id: str,
    body: MessageCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not await messaging_service.ensure_conversation_access(db, user=user, conversation_id=conversation_id):
        raise ForbiddenError("Not a participant in this conversation")
    from app.services.trust import guard_conversation
    await guard_conversation(db, user, conversation_id)
    if not body.attachments:
        msg = await messaging_service.send_message(
            db, user=user, conversation_id=conversation_id, body=body.body, reply_to_id=body.reply_to_id,
            case_source=body.case_source, case_id=body.case_id,
        )
        metadata = await messaging_service.message_metadata(db, user=user, messages=[msg])
        return _message_out(msg, metadata.get(msg.id))
    attachments = []
    for item in body.attachments:
        parsed = _parse_key(item.object_key)
        _require_owner(parsed, user)
        if parsed.purpose != "chat_attachment":
            raise ValidationAppError("Only chat attachments can be sent")
        stat = await _read_stat(parsed)
        mime = normalize_content_type(stat.content_type)
        if item.duration is not None and not mime.startswith("audio/"):
            raise ValidationAppError("Voice notes must be audio")
        attachments.append({
            "object_key": parsed.key, "name": item.name,
            "mime_type": mime, "size": stat.size, "duration": item.duration,
        })
    msg = await messaging_service.send_message(
        db, user=user, conversation_id=conversation_id,
        body=json.dumps({"body": body.body.strip(), "attachments": attachments}),
        kind="attachment", reply_to_id=body.reply_to_id,
        case_source=body.case_source, case_id=body.case_id,
    )
    metadata = await messaging_service.message_metadata(db, user=user, messages=[msg])
    return _message_out(msg, metadata.get(msg.id))


@router.get("/conversations/{conversation_id}/attachments/{message_id}/{index}")
async def attachment_url(
    conversation_id: str,
    message_id: str,
    index: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not await messaging_service.ensure_conversation_access(db, user=user, conversation_id=conversation_id):
        raise ForbiddenError("Not a participant in this conversation")
    msg = await db.get(Message, message_id)
    if msg is None or msg.conversation_id != conversation_id or msg.kind != "attachment":
        raise NotFoundError("Attachment not found")
    attachments = json.loads(msg.body)["attachments"]
    if not 0 <= index < len(attachments):
        raise NotFoundError("Attachment not found")
    parsed = _parse_key(attachments[index]["object_key"])
    if parsed.purpose != "chat_attachment" or parsed.owner_id != msg.sender_id:
        raise ForbiddenError("Invalid attachment")
    return await _access_payload(parsed)


@router.put("/conversations/{conversation_id}/messages/{message_id}/like")
async def like_message(conversation_id: str, message_id: str, body: LikeInput,
                       db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    result = await messaging_service.set_message_like(db, user=user, conversation_id=conversation_id, message_id=message_id, liked=body.liked)
    return {"like_count": result.get("like_count", 0), "liked_by_me": result.get("liked_by_me", False)}


@router.put("/conversations/{conversation_id}/messages/{message_id}/pin")
async def pin_message(conversation_id: str, message_id: str, body: PinInput,
                      db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    pinned = await messaging_service.set_message_pin(db, user=user, conversation_id=conversation_id, message_id=message_id, pinned=body.pinned)
    return {"pinned_message": pinned}


@router.get("/conversations/{conversation_id}/messages/{message_id}", response_model=MessageOut)
async def get_message(conversation_id: str, message_id: str,
                      db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    if not await messaging_service.ensure_conversation_access(db, user=user, conversation_id=conversation_id):
        raise ForbiddenError("Not a participant in this conversation")
    msg = await messaging_service.require_message(db, conversation_id, message_id)
    metadata = await messaging_service.message_metadata(db, user=user, messages=[msg])
    return _message_out(msg, metadata.get(msg.id))



router.include_router(presence_endpoints.router)
