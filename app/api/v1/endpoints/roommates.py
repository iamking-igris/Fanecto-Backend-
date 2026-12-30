from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.api.deps import get_current_user, require_roles
from app.database.session import get_db
from app.integrations.storage.factory import stored_object_url
from app.models.roommate import RoommateConnection, RoommateListing
from app.models.payment import Payment
from app.models.user import User
from app.services import roommate_service, hosted_collection

router = APIRouter(prefix="/roommates", tags=["roommates"])

ImageUrl = Annotated[str, Field(min_length=1, max_length=2048)]

_CLEARABLE_TEXT = (
    "school",
    "campus",
    "preferred_area",
    "housing_type",
    "gender",
    "occupation",
    "level",
)


def _creator_avatar_url(object_key: str | None) -> str | None:
    """Same public URL UserPublic derives from avatar_object_key."""
    if not object_key:
        return None
    return stored_object_url(object_key)


async def _ensure_listing_image_variants(images: list[str] | None) -> None:
    """Best-effort variant generation for roommate photos. Never fails the listing."""
    if not images:
        return
    from urllib.parse import unquote, urlparse

    from app.integrations.storage.purposes import InvalidObjectKey, parse_object_key
    from app.services.image_variants import ensure_variants_for_key

    for value in images:
        raw = (value or "").strip()
        if not raw:
            continue
        if "://" in raw:
            path = unquote(urlparse(raw).path).lstrip("/")
            if path.startswith("api/v1/files/"):
                path = path[len("api/v1/files/") :]
            raw = path
        try:
            parsed = parse_object_key(raw)
        except InvalidObjectKey:
            continue
        if parsed.purpose != "roommate_photo":
            continue
        try:
            await ensure_variants_for_key(parsed.key)
        except Exception:
            continue


def _blank_to_none(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, str) and value.strip() == "":
        return None
    return value


class ListingCreate(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    location: str
    contribution_ngn: int = Field(ge=0)
    roommates_wanted: int = Field(default=1, ge=1, le=10)
    description: str | None = None
    amenities_json: str | None = None
    gender_preference: str | None = None
    move_in_date: str | None = None
    school: str | None = Field(default=None, max_length=200)
    campus: str | None = Field(default=None, max_length=200)
    preferred_area: str | None = Field(default=None, max_length=200)
    housing_type: str | None = Field(default=None, max_length=64)
    gender: str | None = Field(default=None, max_length=32)
    age: int | None = Field(default=None, ge=16, le=100)
    occupation: str | None = Field(default=None, max_length=120)
    level: str | None = Field(default=None, max_length=64)
    images: list[ImageUrl] | None = Field(default=None, max_length=8)

    @field_validator(*_CLEARABLE_TEXT, mode="before")
    @classmethod
    def _clear_blank_text(cls, value: object) -> object:
        return _blank_to_none(value)


class ListingUpdate(BaseModel):
    """Partial update. Omitted fields are left unchanged; explicit null clears nullables."""

    title: str | None = Field(default=None, min_length=3, max_length=300)
    location: str | None = None
    contribution_ngn: int | None = Field(default=None, ge=0)
    roommates_wanted: int | None = Field(default=None, ge=1, le=10)
    description: str | None = None
    amenities_json: str | None = None
    gender_preference: str | None = None
    move_in_date: str | None = None
    school: str | None = Field(default=None, max_length=200)
    campus: str | None = Field(default=None, max_length=200)
    preferred_area: str | None = Field(default=None, max_length=200)
    housing_type: str | None = Field(default=None, max_length=64)
    gender: str | None = Field(default=None, max_length=32)
    age: int | None = Field(default=None, ge=16, le=100)
    occupation: str | None = Field(default=None, max_length=120)
    level: str | None = Field(default=None, max_length=64)
    images: list[ImageUrl] | None = Field(default=None, max_length=8)
    status: Literal["active", "paused", "closed"] | None = None

    @field_validator(*_CLEARABLE_TEXT, mode="before")
    @classmethod
    def _clear_blank_text(cls, value: object) -> object:
        return _blank_to_none(value)

    @model_validator(mode="after")
    def _reject_null_required(self) -> "ListingUpdate":
        for name in ("title", "location", "contribution_ngn", "roommates_wanted"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("status must be active, paused, or closed")
        return self


class ListingOut(BaseModel):
    id: str
    creator_id: str
    title: str
    location: str
    contribution_ngn: int
    roommates_wanted: int
    status: str
    # Creator display_name and creator_avatar_url are resolved by the endpoint.
    description: str | None = None
    amenities_json: str | None = None
    gender_preference: str | None = None
    move_in_date: str | None = None
    school: str | None = None
    campus: str | None = None
    preferred_area: str | None = None
    housing_type: str | None = None
    gender: str | None = None
    age: int | None = None
    occupation: str | None = None
    level: str | None = None
    images: list[str] | None = None
    created_at: datetime
    availability_confirmed_at: datetime
    availability_reminded_at: datetime | None = None
    display_name: str | None = None
    creator_avatar_url: str | None = None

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
    expires_at: datetime | None = None
    listing_title: str | None = None
    seeker_name: str | None = None
    checkout_url: str | None = None
    payment_reference: str | None = None
    payment_status: str | None = None
    payment_provider: str | None = None
    fee: int | None = None

    model_config = {"from_attributes": True}


class DecisionBody(BaseModel):
    accept: bool


async def _attach_creators(db: AsyncSession, listings: list) -> None:
    """Resolve each creator's display_name and avatar URL in one query."""
    creator_ids = {listing.creator_id for listing in listings}
    if not creator_ids:
        return
    rows = await db.execute(
        select(User.id, User.display_name, User.avatar_object_key).where(User.id.in_(creator_ids))
    )
    creators = {uid: (name, key) for uid, name, key in rows.all()}
    for listing in listings:
        name, key = creators.get(listing.creator_id, (None, None))
        listing.display_name = name
        listing.creator_avatar_url = _creator_avatar_url(key)


@router.get("/listings", response_model=list[ListingOut])
async def listings(
    db: AsyncSession = Depends(get_db),
    mine: bool = Query(
        default=False,
        description="When true, return the caller's listings in every status. Requires auth.",
    ),
    authorization: str | None = Header(default=None),
):
    if mine:
        user = await get_current_user(authorization=authorization, db=db)
        rows = await roommate_service.list_listings(db, status=None, creator_id=user.id)
    else:
        rows = await roommate_service.list_listings(db)
    await _attach_creators(db, rows)
    return rows


@router.post("/listings", response_model=ListingOut)
async def create_listing(
    body: ListingCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
):
    listing = await roommate_service.create_listing(db, user=user, **body.model_dump())
    await _ensure_listing_image_variants(listing.images)
    await _attach_creators(db, [listing])
    return listing


@router.patch("/listings/{listing_id}", response_model=ListingOut)
async def update_listing(
    listing_id: str,
    body: ListingUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Owner-only partial update, including status active|paused|closed."""
    listing = await roommate_service.update_listing(
        db,
        user=user,
        listing_id=listing_id,
        updates=body.model_dump(exclude_unset=True),
    )
    if "images" in body.model_fields_set:
        await _ensure_listing_image_variants(listing.images)
    await _attach_creators(db, [listing])
    return listing


@router.post("/listings/{listing_id}/connect", response_model=ConnectionOut)
async def connect(
    listing_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
):
    from app.services.trust import require_identity
    await require_identity(db, user)
    connection = await roommate_service.request_connection(db, user, listing_id)
    result = ConnectionOut.model_validate(connection)
    from app.services.platform_settings import roommate_connection_fee_ngn

    result.fee = roommate_connection_fee_ngn()
    return result


@router.post("/connections/{connection_id}/pay", response_model=ConnectionOut)
async def pay_connection(
    connection_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
):
    from app.services.trust import require_identity
    await require_identity(db, user)
    connection, payment = await hosted_collection.roommate_checkout(db, user, connection_id)
    result = ConnectionOut.model_validate(connection)
    result.checkout_url = payment.get("checkout_url")
    result.payment_reference = payment.get("reference")
    result.payment_status = payment.get("status")
    result.payment_provider = payment.get("provider")
    result.fee = payment.get("amount")
    return result


@router.post("/connections/{connection_id}/decide", response_model=ConnectionOut)
async def decide(
    connection_id: str,
    body: DecisionBody,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    connection = await roommate_service.decide_connection(
        db, user=user, connection_id=connection_id, accept=body.accept
    )
    result = ConnectionOut.model_validate(connection)
    payment = await db.get(Payment, connection.payment_id) if connection.payment_id else None
    if payment:
        result.fee = payment.amount
        result.payment_provider = payment.provider
    return result


@router.get("/connections", response_model=list[ConnectionOut])
async def my_connections(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Connections where the caller is seeker or listing owner (own rows only)."""
    await roommate_service.maintain_availability(db)
    result = await db.execute(
        select(RoommateConnection, Payment, RoommateListing.title, User.display_name)
        .outerjoin(Payment, Payment.id == RoommateConnection.payment_id)
        .outerjoin(RoommateListing, RoommateListing.id == RoommateConnection.listing_id)
        .outerjoin(User, User.id == RoommateConnection.seeker_id)
        .where(
            (RoommateConnection.seeker_id == user.id)
            | (RoommateConnection.creator_id == user.id)
        )
        .order_by(RoommateConnection.created_at.desc())
        .limit(100)
    )
    rows = []
    for connection, payment, title, seeker_name in result.all():
        row = ConnectionOut.model_validate(connection)
        row.listing_title = title
        row.seeker_name = seeker_name
        from app.services.platform_settings import roommate_connection_fee_ngn

        row.fee = roommate_connection_fee_ngn()
        if payment:
            row.fee = payment.amount
            row.payment_provider = payment.provider
            row.payment_status = payment.status
        rows.append(row)
    return rows

