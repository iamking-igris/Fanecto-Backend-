"""Agent lead discovery: landlords with unmanaged listings, plus pitch chats."""
from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.exceptions import ForbiddenError, NotFoundError
from app.database.session import get_db
from app.models.platform import AgentAgreement
from app.models.property import Property
from app.models.user import User
from app.services.property_management import (
    LEAD_PROPERTY_STATUSES,
    is_handed_over,
    public_person,
)
from app.api.v1.endpoints.agreements import open_agreement_chat

router = APIRouter(prefix="/leads", tags=["leads"])


def _require_agent(user: User) -> None:
    if user.role != "agent" or user.account_status != "active":
        raise ForbiddenError("Only agents can browse landlord leads")


async def _unmanaged_properties(db: AsyncSession, landlord_id: str) -> list[Property]:
    pending_or_active = select(AgentAgreement.property_id).where(
        AgentAgreement.property_id == Property.id,
        AgentAgreement.status.in_(("pending", "active")),
    )
    rows = await db.scalars(
        select(Property)
        .where(
            Property.owner_user_id == landlord_id,
            Property.deleted_at.is_(None),
            Property.status.in_(LEAD_PROPERTY_STATUSES),
            or_(Property.agent_user_id.is_(None), Property.agent_user_id == landlord_id),
            ~pending_or_active.exists(),
        )
        .order_by(Property.created_at.desc())
    )
    return [prop for prop in rows if not is_handed_over(prop)]


def _property_summary(prop: Property) -> dict:
    return {
        "id": prop.id,
        "title": prop.title,
        "status": prop.status,
        "property_type": prop.property_type,
        "state": prop.state,
        "city": prop.city,
        "area": prop.area,
        "rent_amount": prop.rent_amount,
        "rent_frequency": prop.rent_frequency,
        "bedrooms": prop.bedrooms,
        "bathrooms": prop.bathrooms,
        "published_at": prop.published_at.isoformat() if prop.published_at else None,
    }


async def _landlord_card(db: AsyncSession, landlord: User, *, include_properties: bool) -> dict | None:
    properties = await _unmanaged_properties(db, landlord.id)
    if not properties:
        return None
    card = {
        **(public_person(landlord) or {}),
        "area": landlord.area,
        "city": landlord.city,
        "bio": landlord.bio,
        "unmanaged_property_count": len(properties),
        "open_to_management": True,
    }
    if include_properties:
        card["properties"] = [_property_summary(prop) for prop in properties]
    else:
        card["properties"] = [_property_summary(prop) for prop in properties[:3]]
    return card


@router.get("/landlords")
async def list_landlord_leads(
    response: Response,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    q: str | None = Query(default=None, max_length=120),
    city: str | None = Query(default=None, max_length=128),
    area: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=50, ge=1, le=100),
):
    """Landlords who still have listings that are not under agent management."""
    response.headers["Cache-Control"] = "private, no-store"
    _require_agent(user)
    query = select(User).where(User.role == "landlord", User.account_status == "active")
    if q:
        like = f"%{q.strip()}%"
        query = query.where(
            or_(
                User.display_name.ilike(like),
                User.city.ilike(like),
                User.area.ilike(like),
                User.bio.ilike(like),
            )
        )
    if city:
        query = query.where(func.lower(User.city) == city.strip().lower())
    if area:
        query = query.where(func.lower(User.area) == area.strip().lower())
    landlords = list(
        (await db.scalars(query.order_by(User.display_name, User.id).limit(limit * 3))).all()
    )
    cards = []
    for landlord in landlords:
        card = await _landlord_card(db, landlord, include_properties=False)
        if card:
            cards.append(card)
        if len(cards) >= limit:
            break
    return cards


@router.get("/landlords/{landlord_id}")
async def landlord_lead(
    landlord_id: str,
    response: Response,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "private, no-store"
    _require_agent(user)
    landlord = await db.get(User, landlord_id)
    if not landlord or landlord.role != "landlord" or landlord.account_status != "active":
        raise NotFoundError("Landlord unavailable")
    card = await _landlord_card(db, landlord, include_properties=True)
    if card is None:
        raise NotFoundError("Landlord has no unmanaged listings")
    return card


@router.post("/landlords/{landlord_id}/chat")
async def pitch_landlord(
    landlord_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Open or return the agreement chat so the agent can pitch management."""
    _require_agent(user)
    landlord = await db.get(User, landlord_id)
    if not landlord or landlord.role != "landlord" or landlord.account_status != "active":
        raise NotFoundError("Landlord unavailable")
    chat = await open_agreement_chat(db, user, landlord.id)
    return {
        "id": chat["id"],
        "conversation_id": chat["id"],
        "landlord_id": landlord.id,
        "context": "agreement",
    }
