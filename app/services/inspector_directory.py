"""Bookable inspector directory cards with batched job and review stats."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.payments.rental_checkout import include_test_history
from app.models.inspection import Inspection, InspectionReport
from app.models.payment import Payment, Refund
from app.models.platform import Review
from app.models.user import User
from app.schemas.availability import availability_for
from app.services.messaging_service import _participant_avatar


def inspector_is_listed(person: User) -> bool:
    if person.role != "inspector" or person.account_status != "active":
        return False
    config = availability_for(person)
    if person.inspector_weekly_schedule is not None and config.status != "open":
        return False
    return True


async def resolve_inspector(db: AsyncSession, raw_id: str | None) -> User | None:
    """Resolve a booking id to an active inspector account.

    Inspector profiles live on the user row, so the directory `id`, `user_id`,
    and any historical profile id are the same canonical user id.
    """
    inspector_id = (raw_id or "").strip()
    if not inspector_id:
        return None
    person = await db.get(User, inspector_id)
    if person is None or person.role != "inspector" or person.account_status != "active":
        return None
    return person


def _paid_inspection_filters():
    return [
        Payment.status.in_(["captured", "settlement_pending", "settled"]),
        Payment.amount > 0,
        Payment.kind == "inspection",
        ~select(Refund.id).where(
            Refund.payment_id == Payment.id, Refund.status.not_in(["failed", "cancelled"])
        ).exists(),
    ]


async def directory_cards(db: AsyncSession, people: list[User]) -> list[dict]:
    listed = []
    seen: set[str] = set()
    for person in people:
        if person.id in seen or not inspector_is_listed(person):
            continue
        seen.add(person.id)
        listed.append(person)
    if not listed:
        return []

    inspector_ids = [person.id for person in listed]
    jobs_by_inspector: dict[str, dict[str, tuple]] = {person.id: {} for person in listed}
    job_rows = await db.execute(
        select(
            Inspection.inspector_id,
            Inspection.id,
            Inspection.completed_at,
            Inspection.seeker_id,
            Payment.provider,
        )
        .join(InspectionReport, InspectionReport.inspection_id == Inspection.id)
        .join(Payment, Payment.inspection_id == Inspection.id)
        .where(
            *_paid_inspection_filters(),
            Payment.payer_id == Inspection.seeker_id,
            Inspection.inspector_id.in_(inspector_ids),
            InspectionReport.inspector_id == Inspection.inspector_id,
            Inspection.status.in_(["report_ready", "completed", "settlement_pending", "settled"]),
            Inspection.completed_at.is_not(None),
            Inspection.cancelled_at.is_(None),
            (
                Inspection.refund_status.is_(None)
                | Inspection.refund_status.in_(["not_applicable", "failed"])
            ),
        )
        .order_by(Inspection.completed_at.desc(), Payment.created_at.desc())
    )
    for inspector_id, job_id, completed_at, seeker_id, provider in job_rows:
        jobs_by_inspector[inspector_id].setdefault(
            job_id,
            (completed_at, seeker_id, provider in (None, "", "mock", "paystack_test", "none")),
        )

    reviews_by_inspector: dict[str, list[Review]] = {person.id: [] for person in listed}
    review_rows = await db.scalars(
        select(Review)
        .where(Review.target_user_id.in_(inspector_ids), Review.target_role == "inspector")
        .order_by(Review.created_at.desc())
    )
    for row in review_rows:
        reviews_by_inspector[row.target_user_id].append(row)

    include_tests = include_test_history()
    cards = []
    for person in listed:
        jobs = jobs_by_inspector[person.id]
        live_ratings = []
        for row in reviews_by_inspector[person.id]:
            key = row.work_id or row.inspection_id
            if not key or key not in jobs or jobs[key][1] != row.author_id:
                continue
            if row.hidden or not 1 <= row.rating <= 5 or row.author_id == person.id:
                continue
            is_test = jobs[key][2]
            if include_tests or not is_test:
                live_ratings.append(row.rating)
        config = availability_for(person)
        cards.append(
            {
                "id": person.id,
                "user_id": person.id,
                "display_name": person.display_name,
                "first_name": person.first_name,
                "last_name": person.last_name,
                "avatar_url": _participant_avatar(person.id, person.avatar_object_key),
                "area": person.area,
                "city": person.city,
                "bio": person.bio or person.inspector_bio,
                "created_at": person.created_at,
                "identity_verified": person.verification_status == "verified",
                "fanecto_verified": person.fanecto_verified,
                "completed": sum(include_tests or not test for _, _, test in jobs.values()),
                "rating": round(sum(live_ratings) / len(live_ratings), 1) if live_ratings else None,
                "review_count": len(live_ratings),
                "availability_status": config.status,
                "service_areas": config.service_areas,
                "inspector_fee_min": person.inspector_fee_min,
                "inspector_fee_max": person.inspector_fee_max,
            }
        )
    return cards
