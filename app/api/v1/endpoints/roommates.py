from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.database.session import get_db
from app.models.roommate import RoommateConnection
from app.models.user import User
from app.services import roommate_service

router = APIRouter(prefix="/roommates", tags=["roommates"])


class ListingCreate(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    location: str
    contribution_ngn: int = Field(ge=0)
    roommates_wanted: int = Field(default=1, ge=1, le=10)
    description: str | None = None
    amenities_json: str | None = None
    gender_preference: str | None = None
    move_in_date: str | None = None


class ListingOut(BaseModel):
    id: str
    creator_id: str
    title: str
    location: str
    contribution_ngn: int
    roommates_wanted: int
    status: str
    # Existing roommate_listings columns exposed additively (no schema change)
    # plus the creator's display_name, resolved by the endpoint.
    description: str | None = None
    amenities_json: str | None = None
    gender_preference: str | None = None
    move_in_date: str | None = None
    created_at: datetime
    display_name: str | None = None

    model_config = {"from_attributes": True}


class ConnectionOut(BaseModel):
    id: str
    listing_id: str
    seeker_id: str
    creator_id: str
    status: str
    paid: bool
    chat_unlocked: bool
    conversation_id: str | None
    # Existing roommate_connections.created_at exposed additively (no schema
    # change) so connection lists can be ordered honestly.
    created_at: datetime

    model_config = {"from_attributes": True}


class DecisionBody(BaseModel):
    accept: bool


async def _attach_display_names(db: AsyncSession, listings: list) -> None:
    """Resolve each listing's creator display_name (single batched query)."""
    creator_ids = {listing.creator_id for listing in listings}
    if not creator_ids:
        return
    rows = await db.execute(
        select(User.id, User.display_name).where(User.id.in_(creator_ids))
    )
    names = {uid: name for uid, name in rows.all()}
    for listing in listings:
        listing.display_name = names.get(listing.creator_id)


@router.get("/listings", response_model=list[ListingOut])
async def listings(db: AsyncSession = Depends(get_db)):
    rows = await roommate_service.list_listings(db)
    await _attach_display_names(db, rows)
    return rows


@router.post("/listings", response_model=ListingOut)
async def create_listing(
    body: ListingCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
):
    listing = await roommate_service.create_listing(db, user=user, **body.model_dump())
    listing.display_name = user.display_name
    return listing


@router.post("/listings/{listing_id}/connect", response_model=ConnectionOut)
async def connect(
    listing_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
):
    return await roommate_service.request_connection(db, user=user, listing_id=listing_id)


@router.post("/connections/{connection_id}/decide", response_model=ConnectionOut)
async def decide(
    connection_id: str,
    body: DecisionBody,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await roommate_service.decide_connection(
        db, user=user, connection_id=connection_id, accept=body.accept
    )


@router.get("/connections", response_model=list[ConnectionOut])
async def my_connections(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Connections where the caller is seeker or listing owner (own rows only)."""
    result = await db.execute(
        select(RoommateConnection)
        .where(
            (RoommateConnection.seeker_id == user.id)
            | (RoommateConnection.creator_id == user.id)
        )
        .order_by(RoommateConnection.created_at.desc())
        .limit(100)
    )
    return list(result.scalars().all())
