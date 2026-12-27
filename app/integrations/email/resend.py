from __future__ import annotations
import httpx
from app.integrations.email.base import EmailMessage, EmailProvider


class EmailProviderError(RuntimeError):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"Resend HTTP {status_code}")


class ResendEmailProvider(EmailProvider):
    name = "resend"

    def __init__(self, api_key: str, sender: str):
        self.api_key, self.sender = api_key, sender

    async def send(self, message: EmailMessage) -> None:
        headers = {"Authorization": "Bearer " + self.api_key}
        if message.idempotency_key:
            headers["Idempotency-Key"] = message.idempotency_key
        payload = {"from": self.sender, "to": [message.to], "subject": message.subject, "text": message.text_body}
        if message.html_body:
            payload["html"] = message.html_body
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post("https://api.resend.com/emails", headers=headers, json=payload)
            # Never log provider response bodies, which could contain addresses or secrets.
            if not response.is_success:
                raise EmailProviderError(response.status_code)
