from __future__ import annotations

import logging

from app.integrations.email.base import EmailMessage, EmailProvider

logger = logging.getLogger(__name__)


class ConsoleEmailProvider(EmailProvider):
    """Development-only sink; never expose account links in logs."""

    name = "console"

    async def send(self, message: EmailMessage) -> None:
        logger.info(
            "Development email discarded (not sent)",
        )
