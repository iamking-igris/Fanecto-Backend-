from __future__ import annotations

import uuid
from typing import Any

from app.integrations.payments.base import PaymentIntentResult, PaymentProvider, WebhookResult


class MockPaymentProvider(PaymentProvider):
    """Local/dev provider. Never use for real money."""

    name = "mock"

    async def create_payment(
        self,
        *,
        amount: int,
        currency: str,
        reference: str,
        email: str,
        metadata: dict[str, Any],
        callback_url: str | None = None,
    ) -> PaymentIntentResult:
        return PaymentIntentResult(
            provider=self.name,
            reference=reference,
            status="pending",
            checkout_url=None,
            raw={"mock": True, "email": email, "metadata": metadata, "callback_url": callback_url},
        )

    async def verify_payment(self, *, reference: str) -> PaymentIntentResult:
        return PaymentIntentResult(
            provider=self.name,
            reference=reference,
            status="captured",
            raw={"mock": True},
        )

    async def parse_webhook(self, *, headers: dict[str, str], body: bytes) -> WebhookResult:
        return WebhookResult(
            provider=self.name,
            event_id=str(uuid.uuid4()),
            reference=headers.get("x-mock-reference", str(uuid.uuid4())),
            status="captured",
            raw={"body": body.decode("utf-8", errors="ignore")},
        )

    async def refund(self, *, reference: str, amount: int | None = None) -> PaymentIntentResult:
        return PaymentIntentResult(
            provider=self.name,
            reference=reference,
            status="refunded",
            raw={"amount": amount},
        )
