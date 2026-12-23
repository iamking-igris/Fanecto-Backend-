"""Record inspection refunds and optionally submit them to Paystack.

Cancellation and access-decline both need a single, idempotent refund row per
captured payment. Mock checkout settles locally. Paystack test/live refunds are
submitted when a transaction reference exists; failures leave the refund queued
for the existing admin send/verify flow.
"""
from __future__ import annotations

import logging

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.integrations.payments import rental_checkout as checkout
from app.models.inspection import Inspection
from app.models.payment import Payment, Refund

logger = logging.getLogger(__name__)

OPEN_REFUND_STATUSES = ("failed", "cancelled")
PAYSTACK_PROVIDERS = {"paystack", "paystack_test"}


async def existing_refund(db: AsyncSession, payment_id: str) -> Refund | None:
    return await db.scalar(
        select(Refund)
        .where(
            Refund.payment_id == payment_id,
            Refund.status.not_in(OPEN_REFUND_STATUSES),
        )
        .order_by(Refund.created_at.desc())
        .limit(1)
    )


async def captured_inspection_payment(db: AsyncSession, inspection_id: str) -> Payment | None:
    return await db.scalar(
        select(Payment)
        .where(
            Payment.inspection_id == inspection_id,
            Payment.kind == "inspection",
            Payment.status.in_(["captured", "settlement_pending", "settled", "refund_pending", "refunded"]),
        )
        .order_by(Payment.created_at.desc())
        .limit(1)
    )


async def record_full_refund(
    db: AsyncSession,
    *,
    inspection: Inspection,
    payment: Payment,
    reason: str,
) -> Refund:
    """Create or reuse a 100% refund and block inspector payout."""
    inspection.payout_status = "not_applicable"
    refund = await existing_refund(db, payment.id)
    if refund is None:
        refund = Refund(
            payment_id=payment.id,
            inspection_id=inspection.id,
            amount=payment.amount,
            status="initiated",
            reason=reason,
        )
        db.add(refund)
        await db.flush()
    inspection.refund_status = inspection.refund_status or refund.status
    if payment.provider == "mock":
        payment.status = "refunded"
        if refund.status == "initiated":
            refund.status = "processed"
        inspection.refund_status = "refunded"
        return refund
    if payment.status == "captured":
        payment.status = "refund_pending"
    inspection.refund_status = "initiated" if refund.status == "initiated" else refund.status
    await submit_paystack_refund(payment, refund)
    if refund.status == "processed":
        payment.status = "refunded"
        inspection.refund_status = "refunded"
    elif refund.status == "processing":
        inspection.refund_status = "processing"
    return refund


async def submit_paystack_refund(payment: Payment, refund: Refund) -> None:
    """Best-effort Paystack refund. Never raises into the cancellation path."""
    if payment.provider not in PAYSTACK_PROVIDERS or not payment.provider_reference:
        return
    if refund.status not in {"initiated", "failed"}:
        return
    mode = checkout.mode()
    if mode not in {"paystack_test", "paystack"}:
        return
    secret = get_settings().payment_secret_key
    expected_prefix = "sk_test_" if payment.provider == "paystack_test" else "sk_live_"
    if not secret.startswith(expected_prefix):
        return
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.post(
                "https://api.paystack.co/refund",
                headers={"Authorization": "Bearer " + secret, "Accept": "application/json"},
                json={
                    "transaction": payment.provider_reference,
                    "currency": "NGN",
                    "amount": refund.amount * 100,
                    "merchant_note": refund.reason or "Fanecto inspection refund",
                },
            )
            payload = response.json() if response.content else {}
    except (httpx.HTTPError, ValueError):
        logger.warning("Paystack refund request failed for inspection payment")
        return
    data = payload.get("data") if isinstance(payload, dict) else None
    if not response.is_success or not isinstance(payload, dict) or payload.get("status") is not True:
        logger.warning("Paystack refund was not accepted; refund remains queued")
        return
    provider_status = ""
    if isinstance(data, dict):
        provider_status = str(data.get("status") or "").lower()
    refund.status = "processed" if provider_status in {"processed", "success"} else "processing"
