from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.database.session import get_db
from app.models.payment import Payment
from app.models.platform import RentPaymentRequest
from app.models.user import User
from app.services import rent_service

router = APIRouter(prefix="/payments", tags=["payments"])


class RentRequestCreate(BaseModel):
    property_id: str
    to_user_id: str
    annual_rent: int = Field(gt=0)
    period_start: str
    period_end: str
    due_date: str
    notes: str | None = None


class RentRequestOut(BaseModel):
    id: str
    property_id: str
    from_user_id: str
    to_user_id: str
    annual_rent: int
    fanecto_fee: int
    total_payable: int
    status: str
    period_start: str
    period_end: str
    due_date: str
    # Existing rent_payment_requests columns exposed additively (no schema
    # change) so the payments UI can render notes, timing and payment link.
    notes: str | None = None
    payment_id: str | None = None
    created_at: datetime
    paid_at: datetime | None = None

    model_config = {"from_attributes": True}


class PaymentOut(BaseModel):
    id: str
    kind: str
    amount: int
    status: str
    provider: str | None
    inspection_id: str | None
    property_id: str | None
    fanecto_fee: int
    # Existing payments columns exposed additively (no schema change) so the
    # history UI can attribute, reference and split each row honestly.
    payer_id: str = ""
    provider_reference: str | None = None
    inspector_share: int = 0
    roommate_connection_id: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


@router.post("/rent-requests", response_model=RentRequestOut)
async def create_rent_request(
    body: RentRequestCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("landlord", "agent")),
):
    return await rent_service.create_rent_request(db, user=user, **body.model_dump())


@router.get("/rent-requests", response_model=list[RentRequestOut])
async def my_rent_requests(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await rent_service.list_rent_requests_for_user(db, user=user)


@router.post("/rent-requests/{request_id}/pay")
async def pay_rent(
    request_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("student", "seeker")),
):
    payment = await rent_service.pay_rent_request(db, user=user, request_id=request_id)
    return {
        "payment_id": payment.id,
        "status": payment.status,
        "amount": payment.amount,
        "provider": payment.provider,
    }


@router.get("/history", response_model=list[PaymentOut])
async def payment_history(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Payment).where(Payment.payer_id == user.id).order_by(Payment.created_at.desc()).limit(100)
    )
    return list(result.scalars().all())
