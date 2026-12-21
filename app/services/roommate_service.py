from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from app.database.session import get_session_factory
from app.models.payment import Payment, Refund
from app.core.permissions import is_seeker_role
from app.models.messaging import Conversation, ConversationParticipant
from app.models.platform import Notification
from app.models.roommate import RoommateConnection, RoommateListing
from app.models.user import User


REQUEST_WINDOW = timedelta(hours=48)
PAYMENT_WINDOW = timedelta(hours=24)
REMINDER_WINDOW = timedelta(days=7)
AVAILABILITY_WINDOW = timedelta(days=8)
UNPAID_STATES = ("pending", "approved", "checkout_pending")
logger = logging.getLogger(__name__)


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def available(listing, at=None):
    at = at or datetime.now(timezone.utc)
    return bool(listing and listing.status == "active" and
                utc(listing.availability_confirmed_at) + AVAILABILITY_WINDOW > at)


def expired(connection, at=None):
    return bool(connection.expires_at and utc(connection.expires_at) <= (at or datetime.now(timezone.utc)))


def notify(db, uid, title, body, tab="sent"):
    db.add(Notification(user_id=uid, title=title, body=body, kind="roommate", link=f"/roommates?tab={tab}"))


async def unlock_chat(db, connection):
    if not connection.paid:
        raise ConflictError("Payment must be verified first")
    if not connection.conversation_id:
        conv = Conversation(context="roommate", roommate_listing_id=connection.listing_id, restricted=False)
        db.add(conv)
        await db.flush()
        for uid in {connection.seeker_id, connection.creator_id}:
            db.add(ConversationParticipant(conversation_id=conv.id, user_id=uid))
        connection.conversation_id = conv.id
    connection.status = "accepted"
    connection.chat_unlocked = True
    connection.expires_at = None


async def expire_for_listing(db, listing, at, *, closed=False):
    # Caller owns the listing lock. Preserve payment references for reconciliation.
    query = select(RoommateConnection).where(
        RoommateConnection.listing_id == listing.id,
        RoommateConnection.paid.is_(False),
        RoommateConnection.status.in_(UNPAID_STATES),
    )
    if not closed:
        query = query.where(RoommateConnection.expires_at <= at)
    rows = list(await db.scalars(query.with_for_update()))
    for c in rows:
        c.status = "expired"
        notify(db, c.seeker_id, "Roommate request expired",
               "Listing is no longer available." if closed else "The response or payment window ended. You can request again if the listing is available.")
    return len(rows)


async def maintain_listing(db, listing, at):
    if listing.status == "active":
        if not available(listing, at):
            listing.status = "paused"
            notify(db, listing.creator_id, "Roommate listing paused", "Confirm availability in My posts to make it visible again.", tab="mine")
            await expire_for_listing(db, listing, at, closed=True)
        elif listing.availability_reminded_at is None and utc(listing.availability_confirmed_at) + REMINDER_WINDOW <= at:
            listing.availability_reminded_at = at
            notify(db, listing.creator_id, "Still looking for a roommate?", "Confirm availability in My posts before your listing is automatically paused.", tab="mine")
    await expire_for_listing(db, listing, at)
    await db.flush()


async def maintain_availability(db, at=None, limit=100):
    at = at or datetime.now(timezone.utc)
    due = select(RoommateConnection.listing_id).where(
        RoommateConnection.paid.is_(False), RoommateConnection.status.in_(UNPAID_STATES),
        RoommateConnection.expires_at <= at)
    rows = list(await db.scalars(select(RoommateListing).where(or_(
        (RoommateListing.status == "active") & (
            (RoommateListing.availability_confirmed_at <= at - AVAILABILITY_WINDOW) |
            ((RoommateListing.availability_confirmed_at <= at - REMINDER_WINDOW) &
             RoommateListing.availability_reminded_at.is_(None))),
        RoommateListing.id.in_(due),
    )).order_by(RoommateListing.id).limit(limit).with_for_update(skip_locked=True)))
    for listing in rows:
        await maintain_listing(db, listing, at)
    return len(rows)


async def availability_loop():
    while True:
        try:
            async with get_session_factory()() as db:
                await maintain_availability(db)
                await db.commit()
        except Exception:
            logger.exception("Roommate availability maintenance failed")
        await asyncio.sleep(60)


async def request_connection(db, user, listing_id):
    listing = await db.get(RoommateListing, listing_id, with_for_update=True, populate_existing=True)
    at = datetime.now(timezone.utc)
    if not available(listing, at):
        raise NotFoundError("Listing not available")
    if not is_seeker_role(user.role) or listing.creator_id == user.id:
        raise ForbiddenError("Not eligible for this connection")
    await expire_for_listing(db, listing, at)
    existing = await db.scalar(select(RoommateConnection).where(
        RoommateConnection.listing_id == listing.id, RoommateConnection.seeker_id == user.id,
        RoommateConnection.status.in_(["pending", "approved", "checkout_pending", "payment_pending", "payment_review", "accepted", "declined"]),
    ).order_by(RoommateConnection.created_at.desc()).limit(1))
    if existing:
        # Declined requests cannot be repeatedly sent to the same owner.
        if existing.status == "declined":
            raise ConflictError("The listing owner declined your request")
        return existing
    c = RoommateConnection(listing_id=listing.id, creator_id=listing.creator_id, seeker_id=user.id,
                           status="pending", paid=False, chat_unlocked=False, expires_at=at + REQUEST_WINDOW)
    db.add(c)
    notify(db, listing.creator_id, "New roommate availability request", "A student wants to connect. Accept or decline within 48 hours. No payment has been made.", tab="requests")
    await db.flush()
    return c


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
    await maintain_availability(db)
    query = select(RoommateListing)
    if creator_id is not None:
        # An owner's own list includes paused and closed rows.
        query = query.where(RoommateListing.creator_id == creator_id)
    elif status is not None:
        query = query.where(RoommateListing.status == status)
        if status == "active":
            query = query.where(RoommateListing.availability_confirmed_at > datetime.now(timezone.utc) - AVAILABILITY_WINDOW)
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
    listing = await db.get(RoommateListing, listing_id, with_for_update=True, populate_existing=True)
    if listing is None:
        raise NotFoundError("Listing not found")
    if listing.creator_id != user.id:
        raise ForbiddenError("Only the listing owner can update this listing")
    for key, value in updates.items():
        if key in {"title", "location"} and isinstance(value, str):
            value = value.strip()
        setattr(listing, key, value)
    at = datetime.now(timezone.utc)
    if updates.get("status") == "active":
        listing.availability_confirmed_at = at
        listing.availability_reminded_at = None
    elif updates.get("status") in {"paused", "closed"}:
        await expire_for_listing(db, listing, at, closed=True)
    listing.updated_at = at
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
    listing = await db.get(RoommateListing, connection.listing_id, with_for_update=True, populate_existing=True)
    await db.refresh(connection, with_for_update=True)
    if connection.creator_id != user.id:
        raise ForbiddenError("Only the listing owner can accept or decline")
    if connection.status != "pending" or expired(connection):
        raise ConflictError("Connection is not pending or has expired")
    if accept:
        if connection.paid:  # Legacy pay-before-approval request.
            await unlock_chat(db, connection)
            notify(db, connection.seeker_id, "Roommate connection accepted", "Your chat is now open.")
        else:
            if not available(listing):
                raise ConflictError("Confirm listing availability first")
            connection.status = "approved"
            connection.expires_at = datetime.now(timezone.utc) + PAYMENT_WINDOW
            notify(db, connection.seeker_id, "Roommate request approved", "Pay the connection fee within 24 hours to unlock chat.")
    else:
        connection.status = "declined"
        connection.chat_unlocked = False
        connection.expires_at = None
        if connection.paid and connection.payment_id:
            payment = await db.get(Payment, connection.payment_id, with_for_update=True)
            if payment and payment.status in {"captured", "settlement_pending", "settled"}:
                existing = await db.scalar(select(Refund.id).where(Refund.payment_id == payment.id))
                if not existing:
                    db.add(Refund(payment_id=payment.id, amount=payment.amount, reason="roommate_owner_declined", status="initiated"))
            notify(db, connection.seeker_id, "Roommate request declined", "Your prior payment has been flagged for refund review. Contact support for updates.")
        else:
            notify(db, connection.seeker_id, "Roommate request declined", "No payment was taken.")
    connection.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return connection
