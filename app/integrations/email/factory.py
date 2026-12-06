from __future__ import annotations

from app.core.config import get_settings
from app.integrations.email.base import EmailProvider
from app.integrations.email.console import ConsoleEmailProvider


def get_email_provider() -> EmailProvider:
    settings = get_settings()
    if settings.email_provider and settings.email_api_key:
        # Future: Resend/Sendgrid adapters
        return ConsoleEmailProvider()
    return ConsoleEmailProvider()
