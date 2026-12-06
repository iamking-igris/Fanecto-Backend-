import json

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.permissions import can_manage_property
from app.database.session import get_db
from app.models.inspection import Inspection, InspectionQuote, InspectionReport
from app.models.property import Property
from app.models.user import User
from app.schemas.inspection import (
    AccessDecisionRequest,
    InspectionPublic,
    InspectionQuoteCreate,
    InspectionRequestCreate,
    QuotePublic,
    QuoteRespondRequest,
    ReportSubmitRequest,
)
from app.services import inspection_service

router = APIRouter(prefix="/inspections", tags=["inspections"])


async def inspection_public(db: AsyncSession, insp: Inspection) -> InspectionPublic:
    """Serialize an Inspection, attaching the latest quote (highest version,
    tie → newest created_at) as `latest_quote`."""
    pub = InspectionPublic.model_validate(insp)
    result = await db.execute(
        select(InspectionQuote)
        .where(InspectionQuote.inspection_id == insp.id)
        .order_by(InspectionQuote.version.desc(), InspectionQuote.created_at.desc())
        .limit(1)
    )
    quote = result.scalars().first()
    pub.latest_quote = QuotePublic.model_validate(quote) if quote else None
    return pub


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


@router.post("/requests", response_model=InspectionPublic)
async def request_inspection(
    body: InspectionRequestCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
) -> InspectionPublic:
    insp = await inspection_service.start_inspection_inquiry(
        db, user=user, property_id=body.property_id, inspector_id=body.inspector_id
    )
    return await inspection_public(db, insp)


@router.post("/quotes", response_model=QuotePublic)
async def create_quote(
    body: InspectionQuoteCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("inspector")),
) -> InspectionQuote:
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
    import uuid

    key = idempotency_key or f"client-{user.id}-{quote_id}-{uuid.uuid4()}"
    payment = await inspection_service.mark_quote_paid_mock(
        db, user=user, quote_id=quote_id, idempotency_key=key
    )
    return {
        "payment_id": payment.id,
        "status": payment.status,
        "amount": payment.amount,
        "provider": payment.provider,
        "note": "Mock capture when PAYMENT_PROVIDER is unset. Wire real provider webhooks before production.",
    }


@router.post("/{inspection_id}/access", response_model=InspectionPublic)
async def access_decision(
    inspection_id: str,
    body: AccessDecisionRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent", "admin")),
) -> InspectionPublic:
    insp = await inspection_service.decide_access(
        db,
        user=user,
        inspection_id=inspection_id,
        decision=body.decision,
        note=body.note,
        suggested_scheduled_at=body.suggested_scheduled_at,
    )
    return await inspection_public(db, insp)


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
        # landlords see via property ownership — simplified list empty unless admin/seeker/inspector
        return []
    result = await db.execute(q.order_by(Inspection.created_at.desc()).limit(100))
    inspections = list(result.scalars().all())
    return [await inspection_public(db, insp) for insp in inspections]


# NOTE: defined before GET /{inspection_id} for clarity; FastAPI matches the
# more specific /{inspection_id}/report path regardless of order.
@router.get("/{inspection_id}/report")
async def get_report(
    inspection_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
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
    return {
        "report_id": report.id,
        "inspection_id": inspection_id,
        "body": json.loads(report.body_json),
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
    return await inspection_public(db, inspection)
