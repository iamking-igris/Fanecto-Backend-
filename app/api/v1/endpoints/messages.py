from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.database.session import get_db
from app.models.messaging import ConversationParticipant
from app.models.user import User
from app.services import messaging_service

router = APIRouter(prefix="/messages", tags=["messages"])


class MessageCreate(BaseModel):
    body: str = Field(min_length=1, max_length=5000)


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

    model_config = {"from_attributes": True}


class MessageOut(BaseModel):
    id: str
    conversation_id: str
    sender_id: str
    body: str
    kind: str
    created_at: object

    model_config = {"from_attributes": True}


@router.get("/conversations", response_model=list[ConversationOut])
async def conversations(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    convs = await messaging_service.list_conversations(db, user=user)
    if not convs:
        return []
    conv_ids = [c.id for c in convs]
    rows = await db.execute(
        select(ConversationParticipant.conversation_id, ConversationParticipant.user_id).where(
            ConversationParticipant.conversation_id.in_(conv_ids)
        )
    )
    by_conv: dict[str, list[str]] = {}
    for conv_id, participant_id in rows.all():
        by_conv.setdefault(conv_id, []).append(participant_id)
    return [
        {
            "id": c.id,
            "context": c.context,
            "property_id": c.property_id,
            "inspection_id": c.inspection_id,
            "roommate_listing_id": c.roommate_listing_id,
            "restricted": c.restricted,
            "created_at": c.created_at,
            "participant_ids": by_conv.get(c.id, []),
        }
        for c in convs
    ]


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
