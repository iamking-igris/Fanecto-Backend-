from __future__ import annotations

from app.core.config import get_settings
from app.integrations.payments.base import PaymentProvider
from app.integrations.payments.mock import MockPaymentProvider


def get_payment_provider() -> PaymentProvider:
    """
    Returns the configured payment provider.
    When PAYMENT_PROVIDER is empty or 'mock', uses MockPaymentProvider.
    Plug Paystack/Flutterwave/etc. behind matching class names later.
    """
    settings = get_settings()
    name = (settings.payment_provider or "mock").strip().lower()
    if name in {"", "mock", "none"}:
        return MockPaymentProvider()
    # Future: if name == "paystack": return PaystackProvider(...)
    # Future: if name == "flutterwave": return FlutterwaveProvider(...)
    return MockPaymentProvider()
