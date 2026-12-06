from __future__ import annotations

import logging

from app.integrations.email.base import EmailMessage, EmailProvider

logger = logging.getLogger(__name__)


class ConsoleEmailProvider(EmailProvider):
    """Logs emails to stdout. Safe default until EMAIL_API_KEY is configured."""

    name = "console"

    async def send(self, message: EmailMessage) -> None:
        logger.info(
            "EMAIL to=%s subject=%s body=%s",
            message.to,
            message.subject,
            message.text_body[:200],
        )
