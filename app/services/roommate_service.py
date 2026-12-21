from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from app.core.permissions import is_seeker_role
from app.models.messaging import Conversation, ConversationParticipant
from app.models.platform import Notification
from app.models.roommate import RoommateConnection, RoommateListing
from app.models.user import User


async def create_listing(
    db: AsyncSession,
    *,
    user: User,
    title: str,
    location: str,
    contribution_ngn: int,
    roommates_wanted: int = 1,
    description: str | None = None,
    amenities_json: str | None = None,
    gender_preference: str | None = None,
    move_in_date: str | None = None,
    school: str | None = None,
    campus: str | None = None,
    preferred_area: str | None = None,
    housing_type: str | None = None,
    gender: str | None = None,
    age: int | None = None,
    occupation: str | None = None,
    level: str | None = None,
    images: list[str] | None = None,
) -> RoommateListing:
    if not is_seeker_role(user.role):
        raise ForbiddenError("Only students and apartment seekers can post roommate listings")
    if contribution_ngn < 0:
        raise ValidationAppError("Invalid contribution amount")
    listing = RoommateListing(
        creator_id=user.id,
        title=title.strip(),
        description=description,
        location=location.strip(),
        contribution_ngn=contribution_ngn,
        roommates_wanted=max(1, roommates_wanted),
        status="active",
        amenities_json=amenities_json,
        gender_preference=gender_preference,
        move_in_date=move_in_date,
        school=school,
        campus=campus,
        preferred_area=preferred_area,
        housing_type=housing_type,
        gender=gender,
        age=age,
        occupation=occupation,
        level=level,
        images=images,
    )
    db.add(listing)
    await db.flush()
    if listing.created_at is None:
        await db.refresh(listing, attribute_names=["created_at"])
    return listing


async def list_listings(
    db: AsyncSession,
    *,
    status: str | None = "active",
    creator_id: str | None = None,
    limit: int = 50,
) -> list[RoommateListing]:
    query = select(RoommateListing)
    if creator_id is not None:
        # An owner's own list includes paused and closed rows.
        query = query.where(RoommateListing.creator_id == creator_id)
    elif status is not None:
        query = query.where(RoommateListing.status == status)
    result = await db.execute(
        query.order_by(RoommateListing.created_at.desc()).limit(limit)
    )
    return list(result.scalars().all())


async def update_listing(
    db: AsyncSession,
    *,
    user: User,
    listing_id: str,
    updates: dict,
) -> RoommateListing:
    listing = await db.get(RoommateListing, listing_id)
    if listing is None:
        raise NotFoundError("Listing not found")
    if listing.creator_id != user.id:
        raise ForbiddenError("Only the listing owner can update this listing")
    for key, value in updates.items():
        if key in {"title", "location"} and isinstance(value, str):
            value = value.strip()
        setattr(listing, key, value)
    listing.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return listing


async def decide_connection(
    db: AsyncSession,
    *,
    user: User,
    connection_id: str,
    accept: bool,
) -> RoommateConnection:
    connection = await db.get(RoommateConnection, connection_id)
    if not connection:
        raise NotFoundError("Connection not found")
    await db.get(RoommateListing, connection.listing_id, with_for_update=True)
    await db.refresh(connection, with_for_update=True)
    if connection.creator_id != user.id:
        raise ForbiddenError("Only the listing owner can accept or decline")
    if connection.status != "pending":
        raise ConflictError("Connection is not pending")
    if not connection.paid:
        raise ConflictError("Connection is not paid")

    if accept:
        connection.status = "accepted"
        connection.chat_unlocked = True
        conv = Conversation(
            context="roommate",
            roommate_listing_id=connection.listing_id,
            restricted=False,
        )
        db.add(conv)
        await db.flush()
        for uid in {connection.seeker_id, connection.creator_id}:
            db.add(ConversationParticipant(conversation_id=conv.id, user_id=uid))
        connection.conversation_id = conv.id
    else:
        connection.status = "declined"
        connection.chat_unlocked = False
    db.add(
        Notification(
            user_id=connection.seeker_id,
            title=(
                "Roommate connection accepted" if accept else "Roommate connection declined"
            ),
            body="The listing owner responded to your connection request.",
            kind="roommate",
            link="/roommates",
        )
    )
    connection.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return connection

