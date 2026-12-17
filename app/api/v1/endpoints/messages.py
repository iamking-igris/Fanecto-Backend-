from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.database.session import get_db
from app.models.user import User
from app.services import messaging_service

router = APIRouter(prefix="/messages", tags=["messages"])


class MessageCreate(BaseModel):
    body: str = Field(min_length=1, max_length=5000)


class RentalConversationCreate(BaseModel):
    """Open a rental chat on a published listing. Inspection is not required."""

    property_id: str = Field(min_length=1, max_length=36)
    # Stored only when this call creates the conversation.
    body: str | None = Field(default=None, max_length=5000)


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
    participant_ids: list[str] = []
    unread_count: int = 0
    last_read_at: datetime | None = None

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

    model_config = {"from_attributes": True}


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
    """Start or return the rental chat between the caller and the landlord.

    Any authenticated user who does not own the listing can open this for a
    published property. No paid inspection or rent request is required.
    Calling it again returns the existing conversation.
    """
    conv = await messaging_service.open_rental_conversation(
        db,
        user=user,
        property_id=body.property_id.strip(),
        body=body.body,
    )
    return await _conversation_out(db, conv, user)


@router.post("/conversations/{conversation_id}/read", response_model=ConversationReadOut)
async def mark_conversation_read(
    conversation_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Mark the caller's place in this thread. Other participants are unchanged."""
    participant = await messaging_service.mark_conversation_read(
        db, user=user, conversation_id=conversation_id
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
    return await messaging_service.list_messages(db, user=user, conversation_id=conversation_id)


@router.post("/conversations/{conversation_id}", response_model=MessageOut)
async def post_message(
    conversation_id: str,
    body: MessageCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await messaging_service.send_message(
        db, user=user, conversation_id=conversation_id, body=body.body
    )
