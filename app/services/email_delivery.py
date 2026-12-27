"""Transaction-bound email outbox; transport runs outside request transactions."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from sqlalchemy import case, delete, event, func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import FanectoError, ValidationAppError
from app.core.security import hash_password, hash_token
from app.integrations.email.templates import build_email
from app.integrations.email.factory import email_ready, get_email_provider, email_config_issues
from app.integrations.email.resend import EmailProviderError
from app.models.email import AccountEmailToken, EmailJob
from app.models.platform import Notification, SupportTicket
from app.models.user import User, SessionToken

logger = logging.getLogger(__name__)
SECURITY = {"reset", "verify", "security"}
WORKFLOW_KINDS = {"rent", "payment", "inspection", "roommate", "agreement", "dispute", "support", "moderation", "verification"}


def now():
    return datetime.now(timezone.utc)


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def origin():
    cfg = get_settings()
    url = urlsplit(cfg.frontend_url.strip())
    if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
        raise RuntimeError("Configure FRONTEND_URL")
    if cfg.environment != "development" and (url.scheme != "https" or url.hostname in {"localhost", "127.0.0.1"}):
        raise RuntimeError("Configure a public HTTPS FRONTEND_URL")
    return f"{url.scheme}://{url.netloc}"


def safe_path(path):
    if isinstance(path, str) and path.startswith("/") and not path.startswith("//") and "\\" not in path and not any(ord(c) < 32 for c in path):
        return path
    return "/settings"


def enqueue(db, user_id, category, subject, body, path=None, token_id=None):
    if not user_id or not email_ready():
        return
    stamp = now()
    db.add(EmailJob(id=str(uuid.uuid4()), user_id=user_id, category=category,
                    subject=subject[:200], body=body, path=path, token_id=token_id,
                    status="pending", attempts=0, created_at=stamp, next_attempt_at=stamp))


def account_token_value(identifier, purpose):
    # The DB holds only an identifier and hash; the actual link requires
    # a server-side HMAC secret and is reconstructed only by the sender.
    signature = hmac.new(get_settings().session_secret.encode(),
                         f"fanecto-email:{purpose}:{identifier}".encode(), hashlib.sha256).hexdigest()
    return f"{identifier}.{signature}"


async def issue_link(db: AsyncSession, user: User, purpose: str, *, welcome: bool = False):
    if not email_ready():
        return
    stamp = now()
    previous = list(await db.scalars(select(AccountEmailToken).where(
        AccountEmailToken.user_id == user.id, AccountEmailToken.purpose == purpose,
        AccountEmailToken.created_at > stamp - timedelta(hours=1)
    ).order_by(AccountEmailToken.created_at.desc())))
    if len(previous) >= 3 or (previous and aware(previous[0].created_at) > stamp - timedelta(seconds=60)):
        logger.info("Account email request cooled down purpose=%s", purpose)
        return
    identifier = secrets.token_urlsafe(32)
    token = account_token_value(identifier, purpose)
    db.add(AccountEmailToken(id=identifier, user_id=user.id, purpose=purpose, token_hash=hash_token(token),
                            email=user.email, created_at=stamp,
                            expires_at=stamp + timedelta(minutes=30 if purpose == "reset" else 1440)))
    if purpose == "reset" and not user.password_hash:
        # OAuth-only accounts have no local password to reset. Give the mailbox
        # owner recovery guidance without exposing account type to the caller.
        enqueue(db, user.id, "security", "Sign in to Fanecto",
                "This Fanecto account uses a connected sign-in provider rather than a password. Open Fanecto and use your usual sign-in provider. Contact support if you need help.", "/login")
    elif purpose == "reset":
        enqueue(db, user.id, "reset", "Reset your Fanecto password",
                "We received a request to reset your Fanecto password. Use the button below to choose a new password.\nThis single-use link expires in 30 minutes. If you did not request a reset, you can safely ignore this email; your password will not change.", token_id=identifier)
    else:
        subject = "Welcome to Fanecto — verify your email" if welcome else "Verify your Fanecto email"
        body = (
            "Thanks for joining Fanecto. We are glad to have you on board!\n"
            "Your account is ready. Confirm your email to receive important account and activity updates."
            if welcome else "Confirm your email address to receive important account and activity updates."
        )
        enqueue(db, user.id, "verify", subject,
                body + "\nThis single-use link expires in 24 hours.", token_id=identifier)


async def request_reset(db, email):
    if not email_ready():
        raise FanectoError("Email recovery is temporarily unavailable.", status_code=503)
    matches = list(await db.scalars(select(User).where(
        func.lower(User.email) == email.strip().lower()).limit(2).with_for_update()))
    user = matches[0] if len(matches) == 1 else None
    if user and user.account_status != "banned":
        await issue_link(db, user, "reset")
        logger.info("Account recovery request processed")
    else:
        logger.info("Account recovery request processed without eligible account")


async def consume_link(db, token, purpose, new_password=None):
    error = ValidationAppError("This link is invalid or expired. Request a new one.")
    identifier, separator, _ = token.partition(".")
    if not separator or len(identifier) > 64 or not hmac.compare_digest(token, account_token_value(identifier, purpose)):
        raise error
    # Lock the account first, then read token state. This serialises concurrent
    # reset attempts, including different links for the same user.
    row = await db.get(AccountEmailToken, identifier)
    if not row:
        raise error
    user = await db.get(User, row.user_id, with_for_update=True, populate_existing=True)
    row = await db.get(AccountEmailToken, identifier, with_for_update=True, populate_existing=True)
    stamp = now()
    if not user or not row or row.purpose != purpose or row.used_at or aware(row.expires_at) <= stamp or row.email != user.email or not hmac.compare_digest(row.token_hash, hash_token(token)):
        raise error
    row.used_at = stamp
    user.email_verified_at = user.email_verified_at or stamp
    if purpose == "reset":
        if not user.password_hash or user.account_status == "banned":
            raise error
        user.password_hash = hash_password(new_password)
        user.auth_version = (user.auth_version or 0) + 1
        for other in await db.scalars(select(AccountEmailToken).where(AccountEmailToken.user_id == user.id, AccountEmailToken.purpose == "reset", AccountEmailToken.used_at.is_(None))):
            other.used_at = stamp
        for session in await db.scalars(select(SessionToken).where(SessionToken.user_id == user.id, SessionToken.revoked_at.is_(None))):
            session.revoked_at = stamp
        enqueue(db, user.id, "security", "Your Fanecto password was changed",
                "Your password was reset. If this was not you, contact Fanecto support immediately.", "/login")
    await db.flush()


def financial_event(title, kind):
    return kind in {"rent", "payment"} or any(word in title.lower() for word in ("payment", "payout", "refund", "settlement", "paid inspection", "awaiting property access", "connection ready"))


@event.listens_for(Session, "before_flush")
def capture_email_events(session, *_):
    if not email_ready():
        return
    activity_enabled = get_settings().email_transactional_enabled
    from app.integrations.payments.rental_checkout import mode
    for item in list(session.new):
        if isinstance(item, Notification):
            kind = item.kind or "general"
            title = item.title
            # Conversation messages (including support chat replies) are in-app only.
            if kind in {"chat", "message", "messages"} or (kind == "support" and "replied" in title.lower()):
                continue
            if kind not in WORKFLOW_KINDS and not (title.lower().startswith(("payout", "test payout", "refund"))):
                continue
            if financial_event(title, kind):
                is_test = mode() != "paystack" or title.lower().startswith("test")
                if is_test and not get_settings().email_test_events:
                    continue
                if is_test and not title.lower().startswith("test"):
                    title = "Test · " + title
            # Do not copy private chat, evidence, financial details, or account
            # numbers into email. The authenticated dashboard holds the details.
            category = "security" if kind == "moderation" or "payout account updated" in title.lower() else "activity"
            if category == "activity" and not activity_enabled:
                continue
            body = "There is an update on your Fanecto account. Sign in to review the details."
            # Only confirmed capture notifications get success copy; pending/review
            # notifications are not payment confirmations. Existing payment flows
            # produce these notices once, after their idempotent capture checks.
            if category == "activity":
                clean_title = title.removeprefix("Test · ").lower()
                payment_copy = {
                    "rent payment confirmed": "A rent payment has been confirmed on Fanecto. Sign in to review the transaction and tenancy details.",
                    "inspection payment confirmed": "An inspection payment has been confirmed on Fanecto. Sign in to review the payment and next steps for property access.",
                    "roommate payment confirmed": "Your roommate connection fee has been confirmed. Sign in to view your payment and connection details.",
                }
                if clean_title in payment_copy:
                    category = "payment"
                    body = payment_copy[clean_title]
                    if title.startswith("Test · "):
                        body = "This is a test payment, not a live transaction.\n" + body
                elif clean_title.startswith("payment under review"):
                    body = "A payment requires further review. Sign in to check the status and contact support if needed. Do not pay again while the payment is under review."
                    if title.startswith("Test · "):
                        body = "This is a test payment, not a live transaction.\n" + body
            enqueue(session, item.user_id, category, title, body, safe_path(item.link))
        elif activity_enabled and isinstance(item, SupportTicket):
            for admin_id in session.scalars(select(User.id).where(User.role == "admin", User.account_status == "active")):
                enqueue(session, admin_id, "activity", "New support request", "A support request needs attention.", "/admin/support")
    if not activity_enabled:
        return
    for user in list(session.dirty):
        if not isinstance(user, User):
            continue
        state = inspect(user)
        if state.attrs.verification_status.history.has_changes():
            if user.verification_status == "pending":
                for admin_id in session.scalars(select(User.id).where(User.role == "admin", User.account_status == "active")):
                    enqueue(session, admin_id, "activity", "Identity verification awaiting review", "A new identity check requires review.", "/admin/verification")
            elif user.verification_status in {"verified", "rejected"}:
                enqueue(session, user.id, "activity", "Identity verification updated", "Sign in to view your verification result.", "/settings")
        if state.attrs.fanecto_verified.history.has_changes():
            enqueue(session, user.id, "activity", "Fanecto Verified status updated", "Sign in to view your account status.", "/settings")


def render_email(job, user, link):
    return build_email(
        to=user.email, subject=job.subject, body=job.body,
        category=job.category, site=origin(), link=link,
        first_name=user.first_name, idempotency_key=job.id,
    )


async def deliver_one(db):
    stamp = now()
    job = await db.scalar(select(EmailJob).where(EmailJob.status == "pending", EmailJob.next_attempt_at <= stamp)
                         .order_by(case((EmailJob.category.in_(SECURITY), 0), else_=1), EmailJob.created_at, EmailJob.id).limit(1).with_for_update(skip_locked=True))
    if not job:
        return False
    user = await db.get(User, job.user_id)
    if not user or (job.category not in SECURITY and (not get_settings().email_transactional_enabled or not user.email_updates or not user.email_verified_at or user.account_status != "active")) or aware(job.created_at) < stamp - timedelta(hours=24):
        job.status = "skipped"
        logger.info("Email skipped job=%s category=%s reason=recipient_or_expiry", job.id, job.category)
        return True
    link = None
    if job.token_id:
        token = await db.get(AccountEmailToken, job.token_id)
        if not token or token.used_at or aware(token.expires_at) <= stamp or token.email != user.email or (token.purpose == "verify" and user.email_verified_at):
            job.status = "skipped"
            logger.info("Email skipped job=%s category=%s reason=link_unavailable", job.id, job.category)
            return True
        link = origin() + "/forgot-password#" + urlencode({"mode": token.purpose, "token": account_token_value(token.id, token.purpose)})
    elif job.path:
        link = origin() + safe_path(job.path)
    try:
        await get_email_provider().send(render_email(job, user, link))
    except Exception as exc:
        job.attempts += 1
        job.status = "failed" if job.attempts >= 5 else "pending"
        job.next_attempt_at = stamp + timedelta(minutes=min(60, 2 ** job.attempts))
        logger.warning("Email delivery failed job=%s category=%s attempt=%s type=%s upstream_status=%s",
                       job.id, job.category, job.attempts, type(exc).__name__,
                       exc.status_code if isinstance(exc, EmailProviderError) else "-")
    else:
        job.status = "sent"
        job.sent_at = stamp
        logger.info("Email accepted by Resend job=%s category=%s", job.id, job.category)
    return True


async def email_loop():
    from app.database.session import get_session_factory
    issues = email_config_issues()
    if issues:
        logger.warning("Email worker disabled: configuration fields=%s", ",".join(issues))
    else:
        logger.info("Email worker ready (Resend)")
    while True:
        try:
            if email_ready():
                async with get_session_factory()() as db:
                    for _ in range(10):
                        if not await deliver_one(db):
                            break
                        await db.commit()
                    cutoff = now() - timedelta(days=7)
                    await db.execute(delete(EmailJob).where(EmailJob.created_at < cutoff))
                    await db.execute(delete(AccountEmailToken).where(AccountEmailToken.expires_at < cutoff))
                    await db.commit()
        except Exception as exc:
            logger.warning("Email worker error type=%s sqlstate=%s", type(exc).__name__,
                           getattr(getattr(exc, "orig", None), "sqlstate", "-"))
        await asyncio.sleep(15)
