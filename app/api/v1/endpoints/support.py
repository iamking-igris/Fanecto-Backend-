from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.database.session import get_db
from app.models.platform import SupportTicket
from app.models.user import User

router = APIRouter(prefix="/support", tags=["support"])


class TicketCreate(BaseModel):
    category: str
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=5)
    related_ref: str | None = None


class TicketOut(BaseModel):
    id: str
    category: str
    subject: str
    description: str
    status: str
    related_ref: str | None
    # Exposed from the existing support_tickets columns (additive — no schema
    # change) so the frontend can render owner + timestamp honestly.
    user_id: str = ""
    created_at: datetime

    model_config = {"from_attributes": True}


@router.post("/tickets", response_model=TicketOut)
async def create_ticket(
    body: TicketCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ticket = SupportTicket(
        user_id=user.id,
        category=body.category,
        subject=body.subject,
        description=body.description,
        related_ref=body.related_ref,
        status="submitted",
    )
    db.add(ticket)
    await db.flush()
    return ticket


@router.get("/tickets", response_model=list[TicketOut])
async def my_tickets(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(SupportTicket)
        .where(SupportTicket.user_id == user.id)
        .order_by(SupportTicket.created_at.desc())
    )
    return list(result.scalars().all())
