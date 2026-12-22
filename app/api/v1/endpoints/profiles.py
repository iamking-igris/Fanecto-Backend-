"""Read-only provider cards and feedback from the paying customer."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.database.session import get_db
from app.integrations.payments.rental_checkout import include_test_history
from app.models.inspection import Inspection, InspectionReport
from app.models.payment import Payment, Refund
from app.models.platform import Review
from app.models.user import User
from app.schemas.availability import availability_for
from app.services.messaging_service import _participant_avatar

router = APIRouter(prefix="/profiles", tags=["profiles"])


async def _provider(db, user_id):
    person = await db.get(User, user_id)
    if not person or person.role not in {"landlord", "agent", "inspector"} or person.account_status != "active":
        raise NotFoundError("Provider profile unavailable")
    return person


def _work(person):
    """A rental is one captured payment per unit, not a listing status.
    Count an inspection once, only after its assigned inspector files the report.
    """
    paid = [
        Payment.status.in_(["captured", "settlement_pending", "settled"]),
        Payment.amount > 0,
        Payment.payer_id != person.id,
        ~select(Refund.id).where(
            Refund.payment_id == Payment.id, Refund.status.not_in(["failed", "cancelled"])
        ).exists(),
    ]
    if person.role == "inspector":
        return (
            select(Inspection.id, Inspection.completed_at, Inspection.seeker_id, Payment.provider)
            .join(InspectionReport, InspectionReport.inspection_id == Inspection.id)
            .join(Payment, Payment.inspection_id == Inspection.id)
            .where(*paid, Payment.kind == "inspection", Payment.payer_id == Inspection.seeker_id,
                   Inspection.inspector_id == person.id, InspectionReport.inspector_id == person.id,
                   Inspection.status.in_(["report_ready", "completed", "settlement_pending", "settled"]),
                   Inspection.completed_at.is_not(None), Inspection.cancelled_at.is_(None),
                   (Inspection.refund_status.is_(None) | Inspection.refund_status.in_(["not_applicable", "failed"])))
            .order_by(Inspection.completed_at.desc(), Payment.created_at.desc())
        )
    return (
        select(Payment.id, Payment.created_at, Payment.payer_id, Payment.provider)
        .where(*paid, Payment.kind == "rental", Payment.property_id.is_not(None),
               (Payment.rental_owner_id == person.id) | (Payment.rental_agent_id == person.id))
        .order_by(Payment.created_at.desc())
    )


@router.get("/inspectors")
async def inspectors_directory(response: Response, db: AsyncSession = Depends(get_db),
                               viewer: User = Depends(get_current_user)):
    """Only public provider data; no email, phone, bank or identity documents."""
    response.headers["Cache-Control"] = "private, no-store"
    if viewer.role not in {"student", "seeker", "admin"}:
        raise ForbiddenError("Only apartment seekers can browse inspectors")
    people = (await db.scalars(select(User).where(
        User.role == "inspector", User.account_status == "active",
    ).order_by(User.display_name, User.id))).all()
    result = []
    for person in people:
        config = availability_for(person)
        if person.inspector_weekly_schedule is not None and config.status != "open":
            continue
        # Reuse the public profile's verified job/review rules. No private fields.
        info = await profile(person.id, response, db, viewer)
        result.append({key: info[key] for key in (
            "id", "display_name", "first_name", "last_name", "avatar_url",
            "area", "city", "bio", "created_at", "identity_verified",
            "fanecto_verified", "completed", "rating", "review_count",
            "availability_status", "service_areas", "inspector_fee_min", "inspector_fee_max",
        )})
    return result


@router.get("/agents")
async def agents_directory(response: Response, db: AsyncSession = Depends(get_db),
                           viewer: User = Depends(get_current_user)):
    if viewer.role not in ("landlord", "admin"):
        raise ForbiddenError("Only landlords can browse agents")
    from app.services.agent_listing_policy import can_publish_agent
    people = await db.scalars(select(User).where(User.role == "agent", User.account_status == "active")
                            .order_by(User.display_name, User.id))
    result = []
    for person in people:
        info = await profile(person.id, response, db, viewer)
        result.append({**info, "eligible": can_publish_agent(person)})
    return result


@router.get("/{user_id}")
async def profile(user_id: str, response: Response, db: AsyncSession = Depends(get_db),
                  viewer: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    person = await _provider(db, user_id)
    jobs = {}
    for key, date, payer, provider in await db.execute(_work(person)):
        jobs.setdefault(key, (date, payer, provider in (None, "", "mock", "paystack_test", "none")))
    reviews = []
    reviewed = set()
    rows = await db.scalars(select(Review).where(
        Review.target_user_id == person.id, Review.target_role == person.role,
    ).order_by(Review.created_at.desc()))
    for row in rows:
        key = row.work_id or row.inspection_id
        if not key or key not in jobs or jobs[key][1] != row.author_id:
            continue
        reviewed.add(key)
        if row.hidden or not 1 <= row.rating <= 5 or row.author_id == person.id:
            continue
        reviews.append(dict(rating=row.rating, comment=row.comment, date=row.created_at,
                            test=jobs[key][2]))
    include_tests = include_test_history()
    live = [r["rating"] for r in reviews if include_tests or not r["test"]]
    test_ratings = [r["rating"] for r in reviews if r["test"]]
    config = availability_for(person) if person.role == "inspector" else None
    return {
        "availability_status": config.status if config else None,
        "service_areas": config.service_areas if config else [],
        "inspector_fee_min": person.inspector_fee_min if config else None,
        "inspector_fee_max": person.inspector_fee_max if config else None,
        "id": person.id, "role": person.role, "display_name": person.display_name,
        "first_name": person.first_name, "last_name": person.last_name,
        "avatar_url": _participant_avatar(person.id, person.avatar_object_key),
        "area": person.area, "city": person.city, "bio": person.bio or person.inspector_bio,
        "school": person.school, "campus": person.campus, "created_at": person.created_at,
        "identity_verified": person.verification_status == "verified",
        "fanecto_verified": person.fanecto_verified,
        "include_test_history": include_tests,
        "completed": sum(include_tests or not test for _, _, test in jobs.values()),
        "test_completed": sum(test for _, _, test in jobs.values()),
        "test_review_count": len(test_ratings),
        "test_rating": round(sum(test_ratings) / len(test_ratings), 1) if test_ratings else None,
        "work": [{"date": date, "test": test} for date, _, test in jobs.values()],
        "review_count": len(live), "rating": round(sum(live) / len(live), 1) if live else None,
        "reviews": reviews,
        # No tenant names, transaction ids of other clients, prices, or exact addresses.
        "reviewable": [
            {"id": key, "date": date, "test": test}
            for key, (date, payer, test) in jobs.items()
            if payer == viewer.id and key not in reviewed and viewer.role in {"student", "seeker"}
            and (include_tests or not test)
        ],
    }


class Feedback(BaseModel):
    work_id: str = Field(min_length=1, max_length=36)
    rating: int = Field(ge=1, le=5, strict=True)
    comment: str = Field(default="", max_length=1000)


@router.post("/{user_id}/reviews", status_code=201)
async def review(user_id: str, body: Feedback, db: AsyncSession = Depends(get_db),
                 viewer: User = Depends(get_current_user)):
    person = await _provider(db, user_id)
    if viewer.role not in {"student", "seeker"} or viewer.id == user_id:
        raise ForbiddenError("Only clients can review a provider")
    inspector = person.role == "inspector"
    key = Inspection.id if inspector else Payment.id
    job = (await db.execute(_work(person).where(key == body.work_id))).first()
    if not job or job[2] != viewer.id:
        raise ForbiddenError("A completed job with this provider is required")
    comment = body.comment.strip() or None
    if inspector:
        inspection = await db.get(Inspection, body.work_id, with_for_update=True)
        if inspection.client_rating is not None or await db.scalar(select(Review.id).where(
            Review.inspection_id == body.work_id, Review.target_user_id == user_id
        )):
            raise ConflictError("Already reviewed")
        inspection.client_rating = body.rating
        inspection.rating_comment = comment
        inspection.rating_submitted_at = datetime.now(timezone.utc)
    db.add(Review(author_id=viewer.id, target_user_id=user_id, target_role=person.role,
                  work_id=body.work_id, inspection_id=body.work_id if inspector else None,
                  rating=body.rating, comment=comment))
    try:
        await db.flush()
    except IntegrityError as exc:
        raise ConflictError("Already reviewed") from exc
    return {"rating": body.rating}

