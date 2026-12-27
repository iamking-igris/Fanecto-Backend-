from urllib.parse import urlsplit
from app.core.config import get_settings
from app.integrations.email.base import EmailProvider
from app.integrations.email.resend import ResendEmailProvider


def email_ready() -> bool:
    settings = get_settings()
    if not settings.email_enabled or settings.email_provider.lower() != "resend" or not settings.email_api_key or not settings.email_from or settings.session_secret == "dev-only-change-me":
        return False
    try:
        url = urlsplit(settings.frontend_url.strip())
    except ValueError:
        return False
    valid_origin = url.scheme in {"http", "https"} and bool(url.hostname) and not url.username and not url.password
    if settings.environment != "development":
        valid_origin = valid_origin and url.scheme == "https" and url.hostname not in {"localhost", "127.0.0.1"}
    return bool(valid_origin)


def get_email_provider() -> EmailProvider:
    if not email_ready():
        raise RuntimeError("Email delivery is not configured")
    settings = get_settings()
    return ResendEmailProvider(settings.email_api_key, settings.email_from)
