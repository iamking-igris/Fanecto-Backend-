from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.database.session import get_db
from app.models.user import User
from app.services import dispute_service

router = APIRouter(prefix="/disputes", tags=["disputes"])


class DisputeCreateBody(BaseModel):
    type: str
    category: str
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=5000)
    against_user_id: str | None = None
    property_id: str | None = None
    inspection_id: str | None = None
    payment_id: str | None = None
    agreement_id: str | None = None
    review_id: str | None = None
    message_id: str | None = None
    evidence: list[str] = Field(default_factory=list)


class DisputeMessageBody(BaseModel):
    body: str = Field(min_length=1, max_length=5000)
    evidence: list[str] | None = None


@router.post("")
async def create_dispute(
    body: DisputeCreateBody,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await dispute_service.create_dispute(db, user=user, body=body.model_dump())


@router.get("/mine")
async def my_disputes(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await dispute_service.list_mine(db, user=user)


@router.get("/{dispute_id}")
async def get_dispute(
    dispute_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await dispute_service.user_detail(db, user=user, dispute_id=dispute_id)


@router.post("/{dispute_id}/messages")
async def message_dispute(
    dispute_id: str,
    body: DisputeMessageBody,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await dispute_service.add_party_message(
        db, user=user, dispute_id=dispute_id, body=body.body, evidence=body.evidence
    )
