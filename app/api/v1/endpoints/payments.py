from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.database.session import get_db
from app.integrations.payments import rental_checkout
from app.models.payment import Payment
from app.models.inspection import Inspection, InspectionQuote
from app.models.property import Property
from app.core.config import get_settings
from app.core.exceptions import NotFoundError
from app.services import hosted_collection
from app.models.platform import RentPaymentRequest as Rent
from app.models.user import User
from app.services import rent_service as rentals
from app.services.platform_settings import roommate_connection_fee_ngn

router = APIRouter(prefix="/payments", tags=["payments"])


class RentRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    property_id: str
    conversation_id: str
    to_user_id: str
    annual_rent: int = Field(gt=0, le=1_000_000_000, strict=True)
    deposit: int = Field(default=0, ge=0, le=1_000_000_000, strict=True)
    months: int | None = Field(default=None, ge=1, le=rentals.MAX_RENT_MONTHS, strict=True)
    period_end: date | None = None  # Exact dates are an alternative to months.
    period_start: date = Field(le=date(9997, 12, 31))
    due_date: date
    notes: str | None = Field(default=None, max_length=2500)
    renewal_of: str | None = None


class Decision(BaseModel):
    action: Literal["accept", "decline", "withdraw"]


class RentRequestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    property_id: str
    from_user_id: str
    to_user_id: str
    conversation_id: str | None
    property_title: str | None
    provider_name: str | None
    tenant_name: str | None
    annual_rent: int
    months: int | None
    deposit: int
    total_payable: int
    status: str
    period_start: str
    period_end: str
    due_date: str
    notes: str | None
    payment_id: str | None
    created_at: datetime
    paid_at: datetime | None
    accepted_at: datetime | None
    reserved_until: datetime | None
    renewal_of: str | None
    checkout_mode: str = "disabled"
    checkout_reference: str | None = None
    test: bool = False
    fanecto_fee: int | None = None
    net_rent: int | None = None
    management_participant: bool = False
    agent_commission: int | None = None


def view(req, user, provider=None, payment_status=None, owner_id=None):
    data = RentRequestOut.model_validate(req)
    # Frozen totals distinguish earlier provider-funded agreements without repricing them.
    added = req.total_payable - req.annual_rent - req.deposit
    data.fanecto_fee = req.fanecto_fee if added == req.fanecto_fee else None
    if user.id != req.to_user_id and not req.payment_id:
        data.checkout_reference = None
    data.checkout_mode = rental_checkout.mode()
    data.test = bool(req.payment_id and provider in (None, "", "mock", "paystack_test", "none"))
    entitled = req.management_agent_id is not None and user.id in (owner_id, req.management_agent_id)
    data.management_participant = entitled
    if entitled:
        data.agent_commission = req.management_commission
        data.net_rent = req.management_commission if user.id == req.management_agent_id else req.annual_rent - req.management_commission
    elif user.id == req.from_user_id:
        data.fanecto_fee = req.fanecto_fee
        data.net_rent = req.annual_rent - req.fanecto_fee if req.months and added == 0 else req.annual_rent
    if req.status in rentals.OPEN and req.due_date < rentals.today().isoformat():
        data.status = "expired"
    if req.status == "paid" and payment_status and payment_status not in ("captured", "settlement_pending", "settled"):
        data.status = payment_status
    return data


@router.post("/rent-requests", response_model=RentRequestOut, response_model_exclude_none=True)
async def create_rent_request(body: RentRequestCreate, db: AsyncSession = Depends(get_db),
                              user: User = Depends(require_roles("landlord", "agent"))):
    from app.services.trust import require_identity, require_property
    await require_identity(db, user)
    await require_property(db, body.property_id)
    req = await rentals.create_rent_request(db, user=user, body=body)
    prop = await db.get(Property, req.property_id)
    return view(req, user, owner_id=prop.owner_user_id)


@router.get("/rent-requests", response_model=list[RentRequestOut], response_model_exclude_none=True)
async def my_rent_requests(response: Response, db: AsyncSession = Depends(get_db),
                           user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    rows = await db.execute(select(Rent, Payment.provider, Payment.status, rentals.unrefunded(), Property.owner_user_id)
        .outerjoin(Payment, Payment.id == Rent.payment_id)
        .outerjoin(Property, Property.id == Rent.property_id)
        .where((Rent.to_user_id == user.id) | (Rent.from_user_id == user.id) |
               ((Rent.payment_id.is_not(None)) & (Rent.management_agent_id.is_not(None)) &
                ((Payment.rental_owner_id == user.id) | (Payment.rental_agent_id == user.id))))
        .order_by(Rent.created_at.desc()))
    return [view(req, user, provider, status if clear else "refunded", owner_id)
            for req, provider, status, clear, owner_id in rows]


@router.post("/rent-requests/{request_id}/respond", response_model=RentRequestOut, response_model_exclude_none=True)
async def respond(request_id: str, body: Decision, db: AsyncSession = Depends(get_db),
                  user: User = Depends(get_current_user)):
    if body.action == "accept":
        from app.services.trust import require_identity, require_property
        req = await db.get(Rent, request_id)
        if req and req.to_user_id == user.id:
            await require_identity(db, user)
            await require_property(db, req.property_id)
    return view(await rentals.respond(db, user, request_id, body.action), user)


@router.post("/rent-requests/{request_id}/pay")
async def pay_rent(request_id: str, db: AsyncSession = Depends(get_db),
                   user: User = Depends(require_roles("student", "seeker"))):
    from app.services.trust import require_identity, require_property
    req = await db.get(Rent, request_id)
    if req and req.to_user_id == user.id and req.status != "paid":
        await require_identity(db, user)
        await require_property(db, req.property_id)
    return await rentals.pay_rent_request(db, user=user, request_id=request_id)


@router.post("/rent-checkout/{reference}/verify")
async def verify_rent(reference: str, db: AsyncSession = Depends(get_db),
                      user: User = Depends(require_roles("student", "seeker"))):
    return await rentals.confirm(db, reference, user)


@router.get("/config")
async def payment_config(user: User = Depends(get_current_user)):
    return {"mode": rental_checkout.mode(),
            "roommate_connection_fee": roommate_connection_fee_ngn(),
            "include_test_history": rental_checkout.include_test_history()}


@router.post("/checkout/{reference}/verify")
async def verify_checkout(reference: str, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require_roles("student", "seeker"))):
    if reference.startswith("rent-"):
        return await rentals.confirm(db, reference, user)
    return await hosted_collection.confirm(db, reference, user)


@router.post("/rent-webhook")
async def rent_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """One authenticated webhook for rental, inspection, roommate and transfers."""
    rental_checkout.authenticate(await request.body(), request.headers)
    event = await request.json()
    data = event.get("data") or {}
    reference = data.get("reference")
    if event.get("event") == "charge.success" and isinstance(reference, str):
        if reference.startswith("rent-"):
            return await rentals.confirm(db, reference)
        if reference.startswith(("insp-", "rm-")):
            return await hosted_collection.confirm(db, reference)
    if event.get("event") in {"transfer.success", "transfer.failed", "transfer.reversed"}:
        from app.api.v1.endpoints.payouts import handle_transfer_event
        await handle_transfer_event(db, event)
    return {"ok": True}


class PaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    kind: str
    amount: int
    status: str
    provider: str | None
    inspection_id: str | None
    property_id: str | None
    fanecto_fee: int | None = None
    payer_id: str
    provider_reference: str | None
    inspector_share: int
    roommate_connection_id: str | None
    created_at: datetime
    inspector_id: str | None = None
    quote_id: str | None = None
    test: bool = False


@router.get("/history", response_model=list[PaymentOut], response_model_exclude_none=True)
async def payment_history(response: Response, db: AsyncSession = Depends(get_db),
                          user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    visible = Payment.payer_id == user.id
    if user.role == "inspector":
        visible = visible | ((Payment.kind == "inspection") & Payment.inspection_id.in_(
            select(Inspection.id).where(Inspection.inspector_id == user.id)) &
            Payment.status.in_(["captured", "settlement_pending", "settled", "refunded", "refund_pending"]))
    if user.role in {"landlord", "agent"}:
        manager = Property.owner_user_id if user.role == "landlord" else Property.agent_user_id
        visible = visible | ((Payment.kind == "inspection") & Payment.inspection_id.in_(
            select(Inspection.id).join(Property, Property.id == Inspection.property_id).where(manager == user.id)) &
            Payment.status.in_(["captured", "settlement_pending", "settled", "refunded", "refund_pending"]))
    rows = await db.scalars(select(Payment).where(visible)
                            .order_by(Payment.created_at.desc()).limit(100))
    billed = set(await db.scalars(select(Rent.payment_id).where(
        Rent.to_user_id == user.id, Rent.payment_id.is_not(None),
        Rent.total_payable == Rent.annual_rent + Rent.deposit + Rent.fanecto_fee,
    )))
    history = []
    for payment in rows:
        row = PaymentOut.model_validate(payment)
        row.test = payment.provider in (None, "", "mock", "paystack_test", "none")
        if payment.kind == "inspection":
            job = await db.get(Inspection, payment.inspection_id)
            quote = await db.scalar(select(InspectionQuote).where(InspectionQuote.payment_id == payment.id))
            row.inspector_id = job.inspector_id if job else None
            row.quote_id = quote.id if quote else None
        if payment.kind == "rental" and payment.id not in billed:
            row.fanecto_fee = None
        history.append(row)
    return history

