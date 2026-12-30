import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.core.permissions import can_manage_property
from app.database.session import get_db
from app.models.inspection import Inspection, InspectionAccessAuthorization, InspectionQuote, InspectionReport
from app.models.property import Property, PropertyImage
from app.models.platform import Notification
from app.integrations.storage.factory import stored_object_url
from app.models.user import User
from app.schemas.auth import UserPublic
from app.schemas.availability import AvailabilityUpdate
from app.schemas.inspection import (
    AccessDecisionRequest,
    ChatInspectorRequest,
    InspectionPublic,
    InspectionPropertySummary,
    InspectionCancelRequest,
    InspectionQuoteCreate,
    InspectionRequestCreate,
    QuotePublic,
    QuoteRespondRequest,
    ReportSubmitRequest,
    SuggestTimeRequest,
)
from app.services import inspection_service, hosted_collection, messaging_service
from app.services.inspection_media import render_report_media
from app.api.v1.endpoints.messages import ConversationOut, _conversation_out

router = APIRouter(prefix="/inspections", tags=["inspections"])


async def inspection_public_many(
    db: AsyncSession, inspections: list[Inspection], user: User | None = None
) -> list[InspectionPublic]:
    """Attach role-scoped job context without exposing private property or user fields.

    Lookups are batched so the jobs list does not issue queries per inspection.
    The callers must select/authorize inspections before invoking this serializer.
    """
    if not inspections:
        return []
    property_ids = {insp.property_id for insp in inspections}
    user_ids = {uid for insp in inspections for uid in (insp.seeker_id, insp.inspector_id)}
    properties = {
        prop.id: prop for prop in (await db.scalars(
            select(Property).where(Property.id.in_(property_ids))
        )).all()
    }
    names = dict((await db.execute(
        select(User.id, User.display_name).where(User.id.in_(user_ids))
    )).all())
    cover_rows = (await db.execute(
        select(
            PropertyImage.property_id,
            PropertyImage.object_key,
            PropertyImage.thumb_object_key,
            PropertyImage.medium_object_key,
        )
        .where(PropertyImage.property_id.in_(property_ids))
        .order_by(PropertyImage.is_cover.desc(), PropertyImage.sort_order, PropertyImage.id)
    )).all()
    covers: dict[str, tuple[str, str | None, str | None]] = {}
    for property_id, object_key, thumb_object_key, medium_object_key in cover_rows:
        covers.setdefault(property_id, (object_key, thumb_object_key, medium_object_key))

    ranked = select(
        InspectionQuote.id,
        func.row_number().over(
            partition_by=InspectionQuote.inspection_id,
            order_by=(InspectionQuote.version.desc(), InspectionQuote.created_at.desc(), InspectionQuote.id.desc()),
        ).label("rank"),
    ).where(InspectionQuote.inspection_id.in_([insp.id for insp in inspections])).subquery()
    quotes = {
        quote.inspection_id: quote for quote in (await db.scalars(
            select(InspectionQuote).join(ranked, ranked.c.id == InspectionQuote.id)
            .where(ranked.c.rank == 1)
        )).all()
    }
    missing_suggestion_ids = [
        insp.id
        for insp in inspections
        if insp.suggested_scheduled_at is None
        and insp.property_authorization_status == "reschedule_suggested"
    ]
    legacy_suggestions: dict[str, InspectionAccessAuthorization] = {}
    if missing_suggestion_ids:
        auth_rows = (
            await db.scalars(
                select(InspectionAccessAuthorization)
                .where(
                    InspectionAccessAuthorization.inspection_id.in_(missing_suggestion_ids),
                    InspectionAccessAuthorization.suggested_scheduled_at.is_not(None),
                )
                .order_by(InspectionAccessAuthorization.created_at.desc())
            )
        ).all()
        for row in auth_rows:
            legacy_suggestions.setdefault(row.inspection_id, row)

    inspector_chats: dict[str, str] = {}
    actor_roles: dict[str, str | None] = {}
    if user is not None:
        inspector_chats = await messaging_service.inspector_conversation_ids_for_viewer(
            db, inspections=inspections, user=user, properties=properties
        )
        for insp in inspections:
            actor_roles[insp.id] = await inspection_service.inspection_actor_role(db, insp, user)

    result = []
    for insp in inspections:
        pub = InspectionPublic.model_validate(insp)
        legacy = legacy_suggestions.get(insp.id)
        if legacy is not None and insp.suggested_scheduled_at is None:
            pub.suggested_scheduled_at = legacy.suggested_scheduled_at
            pub.suggested_by_user_id = pub.suggested_by_user_id or legacy.actor_user_id
            pub.suggested_by_role = pub.suggested_by_role or legacy.actor_role
            pub.suggested_note = pub.suggested_note or legacy.note
            if (pub.reschedule_status or "none") == "none":
                pub.reschedule_status = "pending"
        quote = quotes.get(insp.id)
        pub.latest_quote = QuotePublic.model_validate(quote) if quote else None
        pub.seeker_name = names.get(insp.seeker_id)
        pub.inspector_name = names.get(insp.inspector_id)
        prop = properties.get(insp.property_id)
        if prop:
            cover = covers.get(prop.id)
            cover_url = stored_object_url(cover[0]) if cover else None
            cover_thumb_url = stored_object_url(cover[1]) if cover and cover[1] else None
            cover_medium_url = stored_object_url(cover[2]) if cover and cover[2] else None
            pub.property_summary = InspectionPropertySummary(
                id=prop.id, title=prop.title, area=prop.area, city=prop.city or prop.state,
                cover_url=cover_url,
                cover_thumb_url=cover_thumb_url,
                cover_medium_url=cover_medium_url,
                listing_available=prop.status == "published" and prop.deleted_at is None and prop.available_units > 0,
            )
        for key, value in inspection_service.cancellation_fields(insp).items():
            setattr(pub, key, value)
        actor_role = actor_roles.get(insp.id) if user is not None else None
        schedule_view = insp
        if pub.suggested_scheduled_at and insp.suggested_scheduled_at is None:
            schedule_view = Inspection(
                id=insp.id,
                property_id=insp.property_id,
                seeker_id=insp.seeker_id,
                inspector_id=insp.inspector_id,
                status=insp.status,
                paid_at=insp.paid_at,
                report_status=insp.report_status,
                property_authorization_status=insp.property_authorization_status,
                suggested_scheduled_at=pub.suggested_scheduled_at,
                suggested_by_user_id=pub.suggested_by_user_id,
                suggested_by_role=pub.suggested_by_role,
                suggested_note=pub.suggested_note,
                reschedule_status=pub.reschedule_status or "pending",
            )
        for key, value in inspection_service.reschedule_fields(
            schedule_view, actor_role=actor_role, user_id=user.id if user else None
        ).items():
            setattr(pub, key, value)
        paid_open = bool(insp.paid_at and insp.chat_unlocked and insp.status not in {"cancelled", "declined", "access_declined"})
        pub.inspector_conversation_id = inspector_chats.get(insp.id)
        pub.can_chat_inspector = bool(
            paid_open
            and actor_role in {"landlord", "agent", "admin", "inspector"}
        )
        result.append(pub)
    return result


async def inspection_public(
    db: AsyncSession, insp: Inspection, user: User | None = None
) -> InspectionPublic:
    return (await inspection_public_many(db, [insp], user=user))[0]


async def _ensure_can_view(db: AsyncSession, inspection: Inspection, user: User) -> None:
    """Viewer rule shared by GET /inspections/{id} and .../{id}/report."""
    allowed = (
        user.role == "admin"
        or inspection.seeker_id == user.id
        or inspection.inspector_id == user.id
    )
    if not allowed:
        prop = await db.get(Property, inspection.property_id)
        if prop and can_manage_property(
            role=user.role,
            owner_id=prop.owner_user_id,
            agent_id=prop.agent_user_id,
            user_id=user.id,
        ):
            allowed = True
    if not allowed:
        raise ForbiddenError("Not allowed to view this inspection")


@router.put("/availability", response_model=UserPublic)
async def save_availability(
    body: AvailabilityUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("inspector")),
) -> UserPublic:
    owner = await db.get(User, user.id, with_for_update=True)
    if not owner or owner.role != "inspector" or owner.account_status != "active":
        raise ForbiddenError("Only active inspectors can change their availability")
    owner.inspector_weekly_schedule = body.model_dump()["week"]
    owner.inspector_service_areas = json.dumps(body.service_areas)
    owner.availability_status = body.status
    owner.inspector_availability_updated_at = datetime.now(timezone.utc)
    await db.flush()
    return UserPublic.model_validate(owner)


@router.post("/{inspection_id}/decline", response_model=InspectionPublic)
async def decline_inquiry(inspection_id: str, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require_roles("inspector"))):
    job = await db.get(Inspection, inspection_id, with_for_update=True)
    if not job:
        raise NotFoundError("Inspection not found")
    if user.role != "inspector" or job.inspector_id != user.id:
        raise ForbiddenError("Only the assigned inspector can decline this request")
    if job.status == "declined":
        return await inspection_public(db, job, user)
    if job.status != "requested" or job.paid_at:
        raise ConflictError("Only unquoted requests can be declined here")
    quote = await db.scalar(select(InspectionQuote.id).where(InspectionQuote.inspection_id == job.id).limit(1))
    if quote:
        raise ConflictError("A quote already exists for this request")
    job.status = "declined"
    job.cancelled_at = datetime.now(timezone.utc)
    await inspection_service.add_inspection_notification(
        db,
        user_id=job.seeker_id,
        title="Inspection request declined",
        body="The inspector cannot take this request. You can choose another inspector.",
    )
    await db.flush()
    await inspection_service.queue_inspection_updated(db, job)
    return await inspection_public(db, job, user)


@router.post("/{inspection_id}/start", response_model=InspectionPublic)
async def start_visit(inspection_id: str, db: AsyncSession = Depends(get_db),
                      user: User = Depends(require_roles("inspector"))):
    job = await db.get(Inspection, inspection_id, with_for_update=True)
    if not job:
        raise NotFoundError("Inspection not found")
    if user.role != "inspector" or job.inspector_id != user.id:
        raise ForbiddenError("Only the assigned inspector can start this visit")
    if not job.paid_at or job.property_authorization_status != "approved" or job.status not in {"confirmed", "scheduled", "in_progress"}:
        raise ConflictError("The inspection must be paid and property access approved")
    job.status = "in_progress"
    await db.flush()
    await inspection_service.queue_inspection_updated(db, job)
    return await inspection_public(db, job, user)


@router.post("/requests", response_model=InspectionPublic)
async def request_inspection(
    body: InspectionRequestCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
) -> InspectionPublic:
    from app.services.trust import require_identity, require_property
    await require_identity(db, user)
    await require_property(db, body.property_id)
    inspector_id = body.resolved_inspector_id()
    if not inspector_id:
        raise NotFoundError("Inspector not found")
    inspector = await db.get(User, inspector_id)
    if not inspector:
        raise NotFoundError("Inspector not found")
    await require_identity(db, inspector)
    insp = await inspection_service.start_inspection_inquiry(
        db, user=user, property_id=body.property_id, inspector_id=inspector_id
    )
    return await inspection_public(db, insp, user)


@router.post("/quotes", response_model=QuotePublic)
async def create_quote(
    body: InspectionQuoteCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("inspector")),
) -> InspectionQuote:
    from app.services.trust import require_identity, require_property
    await require_identity(db, user)
    job = await db.get(Inspection, body.inspection_id)
    if job:
        await require_property(db, job.property_id)
    return await inspection_service.create_quote(
        db,
        user=user,
        inspection_id=body.inspection_id,
        scheduled_at=body.scheduled_at,
        inspection_fee=body.inspection_fee,
        transport_fee=body.transport_fee,
        other_fee=body.other_fee,
        other_label=body.other_label,
        note=body.note,
    )


@router.post("/quotes/{quote_id}/respond", response_model=QuotePublic)
async def respond_quote(
    quote_id: str,
    body: QuoteRespondRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
) -> InspectionQuote:
    return await inspection_service.respond_quote(db, user=user, quote_id=quote_id, action=body.action)


@router.post("/quotes/{quote_id}/pay")
async def pay_quote(
    quote_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
    idempotency_key: str | None = None,
) -> dict:
    from app.services.trust import require_identity, require_property
    quote = await db.get(InspectionQuote, quote_id)
    job = await db.get(Inspection, quote.inspection_id) if quote else None
    if job and job.seeker_id == user.id and not job.paid_at:
        await require_identity(db, user)
        await require_property(db, job.property_id)
        inspector = await db.get(User, job.inspector_id) if job.inspector_id else None
        if inspector:
            await require_identity(db, inspector)
    # Idempotency is derived from the quote, never a client-supplied key.
    return await hosted_collection.inspection_checkout(db, user, quote_id)


@router.post("/{inspection_id}/cancel", response_model=InspectionPublic)
async def cancel_inspection(
    inspection_id: str,
    body: InspectionCancelRequest | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InspectionPublic:
    insp = await inspection_service.cancel_inspection(
        db,
        user=user,
        inspection_id=inspection_id,
        reason=body.reason if body else None,
    )
    return await inspection_public(db, insp, user)


@router.post("/{inspection_id}/access", response_model=InspectionPublic)
async def access_decision(
    inspection_id: str,
    body: AccessDecisionRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent", "admin")),
) -> InspectionPublic:
    from app.services.trust import require_identity, require_property
    job = await db.get(Inspection, inspection_id)
    if user.role in {"landlord", "agent", "inspector"} and job and not job.paid_at:
        await require_identity(db, user)
        await require_property(db, job.property_id)
    insp = await inspection_service.decide_access(
        db,
        user=user,
        inspection_id=inspection_id,
        decision=body.decision,
        note=body.note,
        suggested_scheduled_at=body.suggested_scheduled_at,
    )
    return await inspection_public(db, insp, user)


@router.post("/{inspection_id}/suggest-time", response_model=InspectionPublic)
async def suggest_time(
    inspection_id: str,
    body: SuggestTimeRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InspectionPublic:
    from app.services.trust import require_identity, require_property
    job = await db.get(Inspection, inspection_id)
    if user.role in {"landlord", "agent", "inspector"} and job and not job.paid_at:
        await require_identity(db, user)
        await require_property(db, job.property_id)
    suggested_at = inspection_service.parse_suggested_scheduled_at(
        suggested_scheduled_at=body.suggested_scheduled_at,
        suggested_date=body.suggested_date,
        suggested_time=body.suggested_time,
    )
    insp = await inspection_service.suggest_inspection_time(
        db,
        user=user,
        inspection_id=inspection_id,
        suggested_scheduled_at=suggested_at,
        note=body.note or body.reason,
    )
    return await inspection_public(db, insp, user)


@router.post("/{inspection_id}/accept-suggested-time", response_model=InspectionPublic)
async def accept_time(
    inspection_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InspectionPublic:
    from app.services.trust import require_identity, require_property
    job = await db.get(Inspection, inspection_id)
    if user.role in {"landlord", "agent", "inspector"} and job and not job.paid_at:
        await require_identity(db, user)
        await require_property(db, job.property_id)
    insp = await inspection_service.accept_suggested_time(
        db, user=user, inspection_id=inspection_id
    )
    return await inspection_public(db, insp, user)


@router.post("/{inspection_id}/chat-inspector", response_model=ConversationOut)
async def chat_inspector(
    inspection_id: str,
    body: ChatInspectorRequest | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    inspection = await db.get(Inspection, inspection_id, with_for_update=True)
    if not inspection:
        raise NotFoundError("Inspection not found")
    conv = await messaging_service.open_inspector_conversation(
        db,
        user=user,
        inspection=inspection,
        message=(body.message or body.body) if body else None,
    )
    return await _conversation_out(db, conv, user)


@router.post("/{inspection_id}/report")
async def submit_report(
    inspection_id: str,
    body: ReportSubmitRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("inspector")),
) -> dict:
    report = await inspection_service.submit_report(
        db, user=user, inspection_id=inspection_id, body=body.body
    )
    return {"report_id": report.id, "inspection_id": inspection_id, "status": "ready"}


@router.get("/mine", response_model=list[InspectionPublic])
async def my_inspections(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[InspectionPublic]:
    q = select(Inspection)
    if user.role in {"student", "seeker"}:
        q = q.where(Inspection.seeker_id == user.id)
    elif user.role == "inspector":
        q = q.where(Inspection.inspector_id == user.id)
    elif user.role == "admin":
        pass
    else:
        if user.role == "landlord":
            q = q.join(Property, Property.id == Inspection.property_id).where(Property.owner_user_id == user.id)
        elif user.role == "agent":
            q = q.join(Property, Property.id == Inspection.property_id).where(Property.agent_user_id == user.id)
        else:
            return []
    result = await db.execute(q.order_by(Inspection.created_at.desc()).limit(100))
    inspections = list(result.scalars().all())
    return await inspection_public_many(db, inspections, user=user)


# NOTE: defined before GET /{inspection_id} for clarity; FastAPI matches the
# more specific /{inspection_id}/report path regardless of order.
@router.get("/{inspection_id}/report")
async def get_report(
    inspection_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    response: Response = None,
) -> dict:
    inspection = await db.get(Inspection, inspection_id)
    if not inspection:
        raise NotFoundError("Inspection not found")
    await _ensure_can_view(db, inspection, user)
    result = await db.execute(
        select(InspectionReport).where(InspectionReport.inspection_id == inspection_id)
    )
    report = result.scalar_one_or_none()
    if not report:
        raise NotFoundError("Report not found")
    if response is not None:
        response.headers["Cache-Control"] = "private, no-store"
    return {
        "report_id": report.id,
        "inspection_id": inspection_id,
        "body": await render_report_media(json.loads(report.body_json), inspection.inspector_id),
        "submitted_at": report.submitted_at.isoformat(),
        "status": "ready",
    }


@router.get("/{inspection_id}", response_model=InspectionPublic)
async def get_inspection(
    inspection_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InspectionPublic:
    inspection = await db.get(Inspection, inspection_id)
    if not inspection:
        raise NotFoundError("Inspection not found")
    await _ensure_can_view(db, inspection, user)
    return await inspection_public(db, inspection, user)



