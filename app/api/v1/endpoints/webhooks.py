"""Provider webhook endpoints. Verify signatures when secrets are configured."""

from __future__ import annotations

from fastapi import APIRouter, Header, Request

from app.core.config import get_settings
from app.integrations.payments.factory import get_payment_provider

router = APIRouter(prefix="/payments", tags=["payments-webhooks"])


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    x_paystack_signature: str | None = Header(default=None),
    x_flutterwave_signature: str | None = Header(default=None),
) -> dict:
    """
    Payment provider webhook.
    When PAYMENT_PROVIDER is unset/mock, accepts payload for local testing only.
    When a real provider is configured, signature verification must pass.

    This stub does not yet decide that a rental was captured. When it does,
    call mark_property_rented for kind "rental" only. Inspection and roommate
    fees must not take a listing off the market. The live hook today is
    pay_rent_request.
    """
    settings = get_settings()
    body = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}

    provider = get_payment_provider()
    if settings.payment_provider and settings.payment_webhook_secret:
        # Real providers: implement signature checks inside provider.parse_webhook
        result = await provider.parse_webhook(headers=headers, body=body)
        return {
            "ok": True,
            "provider": result.provider,
            "event_id": result.event_id,
            "reference": result.reference,
            "status": result.status,
        }

    # Dev/mock path
    return {
        "ok": True,
        "provider": provider.name,
        "note": "Webhook accepted in mock/dev mode. Configure PAYMENT_* for production verification.",
        "bytes": len(body),
        "signatures_seen": {
            "paystack": bool(x_paystack_signature),
            "flutterwave": bool(x_flutterwave_signature),
        },
    }
