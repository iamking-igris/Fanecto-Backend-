from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PaymentIntentResult:
    provider: str
    reference: str
    status: str  # initiated | pending | captured | failed
    checkout_url: str | None = None
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class WebhookResult:
    provider: str
    event_id: str
    reference: str
    status: str
    amount: int | None = None
    currency: str = "NGN"
    raw: dict[str, Any] | None = None


class PaymentProvider(ABC):
    """Provider-agnostic payment interface. Wire real SDK behind this."""

    name: str = "base"

    @abstractmethod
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
        raise NotImplementedError

    @abstractmethod
    async def verify_payment(self, *, reference: str) -> PaymentIntentResult:
        raise NotImplementedError

    @abstractmethod
    async def parse_webhook(
        self,
        *,
        headers: dict[str, str],
        body: bytes,
    ) -> WebhookResult:
        raise NotImplementedError

    @abstractmethod
    async def refund(self, *, reference: str, amount: int | None = None) -> PaymentIntentResult:
        raise NotImplementedError
