from urllib.parse import urlsplit
from app.core.config import get_settings
from app.integrations.email.base import EmailProvider
from app.integrations.email.resend import ResendEmailProvider


def email_config_issues() -> list[str]:
    settings = get_settings()
    issues = []
    if not settings.email_enabled:
        issues.append("EMAIL_ENABLED")
    if settings.email_provider.strip().lower() != "resend":
        issues.append("EMAIL_PROVIDER")
    if not settings.email_api_key.strip():
        issues.append("EMAIL_API_KEY")
    if not settings.email_from.strip():
        issues.append("EMAIL_FROM")
    if not settings.session_secret.strip() or settings.session_secret == "dev-only-change-me":
        issues.append("SESSION_SECRET")
    try:
        url = urlsplit(settings.frontend_url.strip())
        valid = url.scheme in {"http", "https"} and bool(url.hostname) and not url.username and not url.password
        if settings.environment != "development":
            valid = valid and url.scheme == "https" and url.hostname not in {"localhost", "127.0.0.1"}
        if not valid:
            issues.append("FRONTEND_URL")
    except ValueError:
        issues.append("FRONTEND_URL")
    return issues


def email_ready() -> bool:
    return not email_config_issues()

def get_email_provider() -> EmailProvider:
    if not email_ready():
        raise RuntimeError("Email delivery is not configured")
    settings = get_settings()
    return ResendEmailProvider(settings.email_api_key.strip(), settings.email_from.strip())
