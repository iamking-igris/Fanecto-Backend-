from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    text_body: str
    html_body: str | None = None
    idempotency_key: str | None = None


class EmailProvider(ABC):
    name: str = "base"

    @abstractmethod
    async def send(self, message: EmailMessage) -> None:
        raise NotImplementedError
