"""Listing status transitions that more than one caller needs.

`mark_property_rented` is the only place a listing becomes rented. Call it
when a rent payment for that property succeeds (today: `pay_rent_request`;
later: a Paystack or Flutterwave webhook once the event is a captured rental).
Do not call it for inspection fees or roommate connection fees.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, NotFoundError
from app.models.platform import Notification
from app.models.property import Property

logger = logging.getLogger(__name__)

STATUS_DRAFT = "draft"
STATUS_PUBLISHED = "published"
STATUS_UNPUBLISHED = "unpublished"
STATUS_RENTED = "rented"
STATUS_DELETED = "deleted"

# Public search and geo results. Everything else is hidden there.
PUBLIC_LISTING_STATUS = STATUS_PUBLISHED

# Owner (and the listing agent, and an admin) can still open these.
OWNER_VISIBLE_STATUSES = frozenset(
    {STATUS_DRAFT, STATUS_PUBLISHED, STATUS_UNPUBLISHED, STATUS_RENTED}
)


def has_active_paid_rental(prop: Property) -> bool:
    """True while a successful rent payment still has this listing off the market.

    Relisting clears `rented_at` and sets status back to published, which ends
    the active tenancy. Older Payment and RentPaymentRequest rows stay in the
    ledger and do not by themselves block a delete.
    """
    if prop.status == STATUS_DELETED or prop.deleted_at is not None:
        return False
    return prop.status == STATUS_RENTED or prop.rented_at is not None


async def mark_property_rented(
    db: AsyncSession,
    *,
    property_id: str,
    renter_user_id: str,
    rented_at: datetime | None = None,
) -> Property:
    """Take a listing off the market because its rent was paid.

    Idempotent. A second call, including a webhook retry, leaves the current
    renter and timestamp in place and does not send another notification.
    A deleted listing is rejected. The property row and the notification are
    written in the caller's transaction.
    """
    prop = await db.get(Property, property_id)
    if prop is None:
        raise NotFoundError("Property not found")
    if prop.status == STATUS_DELETED or prop.deleted_at is not None:
        raise ConflictError("Cannot mark a deleted property as rented")
    if prop.status == STATUS_RENTED:
        return prop

    when = rented_at or datetime.now(timezone.utc)
    result = await db.execute(
        update(Property)
        .where(
            Property.id == property_id,
            Property.deleted_at.is_(None),
            Property.status.notin_([STATUS_RENTED, STATUS_DELETED]),
        )
        .values(
            status=STATUS_RENTED,
            rented_by_user_id=renter_user_id,
            rented_at=when,
            updated_at=when,
        )
        .execution_options(synchronize_session=False)
    )
    await db.refresh(prop)
    if result.rowcount != 1:
        if prop.status == STATUS_RENTED:
            return prop
        raise ConflictError("Cannot mark a deleted property as rented")

    db.add(
        Notification(
            user_id=prop.owner_user_id,
            title="Your listing is rented",
            body=(
                f'"{prop.title}" was paid for and has been taken off the market.'
            ),
            kind="rent",
            link=f"/properties/{prop.id}",
        )
    )
    await db.flush()
    logger.info("Property marked rented: property_id=%s", prop.id)
    return prop
