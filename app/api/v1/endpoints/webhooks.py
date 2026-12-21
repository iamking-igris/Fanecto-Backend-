"""Compatibility URL for the shared, signature-verified Paystack webhook."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.v1.endpoints.payments import rent_webhook
from app.database.session import get_db

router = APIRouter(prefix="/payments", tags=["payments-webhooks"])


@router.post("/webhook")
async def payment_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    return await rent_webhook(request, db)
