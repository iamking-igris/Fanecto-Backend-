"""Recover pending hosted checkouts even when redirect/webhook delivery is missed."""
import asyncio
import logging

from sqlalchemy import select

from app.core.exceptions import FanectoError
from app.database.session import get_session_factory
from app.integrations.payments import rental_checkout as checkout
from app.models.payment import Payment
from app.models.platform import RentPaymentRequest as Rent
from app.services import hosted_collection, rent_service

logger = logging.getLogger(__name__)
BATCH_SIZE = 12
INTERVAL = 30


async def pending_refs(db, mode, rent_cursor="", other_cursor="", limit=BATCH_SIZE):
    """Rotate through each durable queue, keeping late and uncertain references."""
    rents = select(Rent.checkout_reference).where(
        Rent.payment_id.is_(None), Rent.checkout_reference.is_not(None),
        Rent.checkout_reference > rent_cursor,
    )
    # Old unprefixed rent references predate mode tagging. The provider's API
    # and verified domain still determine whether they belong to this mode.
    opposite = "rent-live-%" if mode == "paystack_test" else "rent-test-%"
    rents = rents.where(Rent.checkout_reference.like("rent-%"),
                        ~Rent.checkout_reference.like(opposite))
    others = select(Payment.provider_reference).where(
        Payment.kind.in_(["inspection", "roommate"]), Payment.status == "initiated",
        Payment.provider == mode, Payment.provider_reference.is_not(None),
        Payment.provider_reference > other_cursor,
    )
    return (
        list(await db.scalars(rents.order_by(Rent.checkout_reference).limit(limit))),
        list(await db.scalars(others.order_by(Payment.provider_reference).limit(limit))),
    )


async def reconcile_pending(factory, mode, cursors=("", ""), limit=BATCH_SIZE):
    """One bounded pass. Each checkout commits independently; failures retry later."""
    if mode not in ("paystack_test", "paystack") or checkout.mode() != mode:
        return ("", "")
    async with factory() as db:
        rental_refs, other_refs = await pending_refs(db, mode, *cursors, limit=limit)
    throttle = asyncio.Semaphore(4)

    async def check(reference, confirm):
        async with throttle:
            try:
                async with factory() as db:
                    await confirm(db, reference)
                    await db.commit()
            except FanectoError:
                # Missing/abandoned provider attempts or transient verification
                # failures remain pending. Never mark them paid speculatively.
                logger.debug("Pending checkout not reconciled")
            except Exception:
                logger.exception("Checkout reconciliation failed")

    await asyncio.gather(
        *(check(ref, rent_service.confirm) for ref in rental_refs),
        *(check(ref, hosted_collection.confirm) for ref in other_refs),
    )
    # Wrap the keyset scan after the end of each queue. No permanently stuck
    # first batch or destructive expiry of payment evidence.
    return (
        rental_refs[-1] if len(rental_refs) == limit else "",
        other_refs[-1] if len(other_refs) == limit else "",
    )


async def reconciliation_loop():
    cursors = ("", "")
    previous_mode = None
    while True:
        try:
            mode = checkout.mode()
            if mode != previous_mode:
                cursors = ("", "")
                previous_mode = mode
            if mode in ("paystack_test", "paystack"):
                cursors = await reconcile_pending(get_session_factory(), mode, cursors)
        except Exception:
            logger.exception("Payment reconciliation pass failed")
        await asyncio.sleep(INTERVAL)
