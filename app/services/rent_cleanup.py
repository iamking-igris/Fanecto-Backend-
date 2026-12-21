"""Remove stale, unpaid rental offers without destroying payment evidence."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import aliased

from app.database.session import get_session_factory
from app.models.messaging import ConversationPin, Message, MessageLike, MessageReply
from app.models.payment import Payment
from app.models.platform import RentPaymentRequest as Rent

logger = logging.getLogger(__name__)
GRACE = timedelta(hours=6)
LAGOS = ZoneInfo("Africa/Lagos")
BATCH_SIZE = 200


async def cleanup_expired_requests(db, *, at=None):
    at = at or datetime.now(timezone.utc)
    # A due date is valid through the end of that calendar day in Lagos.
    cutoff = (at.astimezone(LAGOS) - GRACE).date().isoformat()
    child = aliased(Rent)
    safe = (
        Rent.checkout_reference.is_(None),
        Rent.checkout_url.is_(None),
        ~select(child.id).where(child.renewal_of == Rent.id).exists(),
        ~select(Payment.id).where(Payment.idempotency_key == "rent-" + Rent.id).exists(),
    )
    # Select only offers safe to fully delete; preserve checkout attempts for
    # late webhooks, including those received after the reservation ended.
    rows = list(await db.scalars(
        select(Rent.id).where(
            Rent.status.in_(("awaiting_acceptance", "awaiting_payment", "expired")),
            Rent.due_date < cutoff,
            Rent.payment_id.is_(None),
            Rent.paid_at.is_(None),
            or_(Rent.reserved_until.is_(None), Rent.reserved_until <= at),
            *safe,
        ).order_by(Rent.due_date, Rent.id).limit(BATCH_SIZE)
        .with_for_update(skip_locked=True)
    ))
    if not rows:
        return 0
    cards = list(await db.scalars(select(Message.id).where(
        Message.kind == "rent", Message.quote_id.in_(rows)
    )))
    if cards:
        # Explicitly clean dependent metadata, including on SQLite where
        # foreign-key cascades may be disabled. Other messages stay intact.
        await db.execute(delete(ConversationPin).where(ConversationPin.message_id.in_(cards)))
        await db.execute(delete(MessageLike).where(MessageLike.message_id.in_(cards)))
        await db.execute(delete(MessageReply).where(or_(
            MessageReply.message_id.in_(cards), MessageReply.reply_to_id.in_(cards)
        )))
        await db.execute(delete(Message).where(Message.id.in_(cards)))
    await db.execute(delete(Rent).where(Rent.id.in_(rows)))
    return len(rows)


async def cleanup_loop():
    """Run on startup and every minute while the API is awake."""
    while True:
        try:
            async with get_session_factory()() as db:
                removed = await cleanup_expired_requests(db)
                await db.commit()
                if removed:
                    logger.info("Expired unpaid rental offers removed: %s", removed)
        except Exception:
            # A transient DB outage must not terminate the worker or the API.
            logger.exception("Rental offer cleanup failed")
        await asyncio.sleep(60)
