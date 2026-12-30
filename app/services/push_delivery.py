"""Web Push outbox. No chat text, payment amounts or identity data in payloads."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlencode
from functools import lru_cache

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import delete, event, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.platform import Notification
from app.models.push import PushJob, PushSubscription
from app.models.user import User

logger = logging.getLogger(__name__)
_schema_ready = False
ALLOWED_HOSTS = {"fcm.googleapis.com", "updates.push.services.mozilla.com", "push.services.mozilla.com", "web.push.apple.com"}
ALLOWED_SUFFIXES = (".push.apple.com", ".notify.windows.com", ".push.services.mozilla.com")
CATEGORY_COPY = {
    "inspection": ("Inspection update", "Open Fanecto to review your inspection."),
    "payment": ("Payment update", "Open Fanecto to review your payment status."),
    "rent": ("Rental update", "Open Fanecto to review your rental activity."),
    "roommate": ("Roommate update", "Open Fanecto to review your roommate requests."),
    "agreement": ("Agreement update", "Open Fanecto to review your agreement."),
    "announcement": ("Fanecto announcement", "There is a new announcement in Fanecto."),
    "support": ("Support update", "Open Fanecto to review your support request."),
    "dispute": ("Support update", "Open Fanecto to review your case."),
    "verification": ("Account update", "Open Fanecto to review your account status."),
    "general": ("Fanecto update", "You have a new update in Fanecto."),
}


def now():
    return datetime.now(timezone.utc)


def aware(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def b64decode(value: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value):
        raise ValueError("invalid base64url")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def valid_endpoint(value: str) -> bool:
    try:
        u = urlsplit(value)
        host = u.hostname or ""
        return (
            len(value) <= 2048 and u.scheme == "https" and not u.username and not u.password
            and u.port in (None, 443) and bool(u.path.strip("/")) and not u.fragment
            and not any(ord(c) <= 32 for c in value) and "\\" not in value
            and (host in ALLOWED_HOSTS or any(host.endswith(suffix) for suffix in ALLOWED_SUFFIXES))
        )
    except ValueError:
        return False


def validate_subscription(endpoint: str, p256dh: str, auth: str):
    try:
        if not valid_endpoint(endpoint) or len(b64decode(auth)) != 16:
            raise ValueError()
        key = b64decode(p256dh)
        if len(key) != 65 or key[0] != 4:
            raise ValueError()
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), key)
    except (ValueError, TypeError):
        from app.core.exceptions import ValidationAppError
        raise ValidationAppError("Invalid or unsupported push subscription") from None


def configured() -> bool:
    cfg = get_settings()
    return cfg.push_enabled and valid_vapid(cfg.push_vapid_public_key, cfg.push_vapid_private_key, cfg.push_vapid_subject)


@lru_cache(maxsize=4)
def valid_vapid(public_key: str, private_key: str, subject: str) -> bool:
    try:
        public = b64decode(public_key)
        private = serialization.load_der_private_key(b64decode(private_key), password=None)
        if not isinstance(private, ec.EllipticCurvePrivateKey) or not isinstance(private.curve, ec.SECP256R1):
            return False
        expected = private.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return public == expected and subject.startswith("mailto:") and "@" in subject and not any(c.isspace() for c in subject)
    except Exception:
        return False


def ready() -> bool:
    return _schema_ready and configured()


def safe_path(path):
    if isinstance(path, str) and path.startswith("/") and not path.startswith("//") and "\\" not in path and not any(ord(c) < 32 for c in path):
        return path[:500]
    return "/"


def device_dict(row):
    return {"id": row.id, "messages": row.messages, "activity": row.activity, "announcements": row.announcements}


def enqueue_for_device(session, row, category, title, body, path, tag):
    stamp = now()
    job = PushJob(id=str(uuid.uuid4()), subscription_id=row.id, user_id=row.user_id,
                        category=category, title=title[:120], body=body[:240], path=safe_path(path),
                        tag=tag[:100], status="pending", attempts=0, created_at=stamp, next_attempt_at=stamp)
    session.add(job)
    return job


def enqueue(session: Session, user_id: str, category: str, title: str, body: str, path, tag):
    if not user_id or not ready():
        return
    rows = session.scalars(
        select(PushSubscription).join(User, User.id == PushSubscription.user_id).where(
            PushSubscription.user_id == user_id, PushSubscription.auth_version == User.auth_version,
            User.account_status.not_in(("banned", "suspended")), getattr(PushSubscription, category).is_(True)
        )
    ).all()
    for row in rows:
        enqueue_for_device(session, row, category, title, body, path, tag)


def enqueue_notification(session: Session, user_id, kind, original_title, path, notification_id):
    category = "announcements" if kind == "announcement" else "activity"
    title, body = CATEGORY_COPY.get(kind or "general", CATEGORY_COPY["general"])
    if (original_title or "").lower().startswith("test"):
        title = "Test · " + title
    enqueue(session, user_id, category, title, body, path, "notice-" + notification_id)


@event.listens_for(Session, "before_flush")
def queue_new_notifications(session, _flush_context, _instances):
    if not ready():
        return
    for row in list(session.new):
        if isinstance(row, Notification) and row.user_id:
            if not row.id:
                row.id = str(uuid.uuid4())
            enqueue_notification(session, row.user_id, row.kind, row.title, row.link, row.id)


async def queue_message(db, ids, sender_id, conversation_id):
    if not ready():
        return
    # The actual participants are supplied by the server-side message service.
    # Never send the sender a notification about their own message.
    def run(session):
        for user_id in set(ids) - {sender_id}:
            role = session.scalar(select(User.role).where(User.id == user_id))
            if role is None:
                continue
            route = "/messages" if role in {"student", "seeker"} else f"/{role}/messages"
            enqueue(session, user_id, "messages", "New message", "You have a new message on Fanecto.",
                    route + "?" + urlencode({"c": conversation_id}), "chat-" + conversation_id)
    await db.run_sync(run)


def send_push(row, job) -> int:
    # User-supplied endpoints are restricted to recognised browser push
    # providers. Never follow redirects or log subscription/auth details.
    if not valid_endpoint(row.endpoint):
        return 410
    from pywebpush import webpush, WebPushException
    from py_vapid import Vapid
    import requests

    class NoRedirectSession(requests.Session):
        def request(self, method, url, **kwargs):
            kwargs["allow_redirects"] = False
            return super().request(method, url, **kwargs)

    cfg = get_settings()
    payload = json.dumps({"title": job.title, "body": job.body, "path": job.path,
                          "tag": job.tag, "subscriptionId": row.id})
    try:
        with NoRedirectSession() as session:
            response = webpush(
                subscription_info={"endpoint": row.endpoint, "keys": {"p256dh": row.p256dh, "auth": row.auth}},
                data=payload, vapid_private_key=Vapid.from_der(cfg.push_vapid_private_key.encode()),
                vapid_claims={"sub": cfg.push_vapid_subject}, ttl=3600, timeout=8,
                requests_session=session,
            )
            return response.status_code
    except WebPushException as exc:
        return exc.response.status_code if exc.response is not None else 503
    except Exception as exc:
        logger.warning("Web Push transport failed (%s)", type(exc).__name__)
        return 503


async def deliver_one(db):
    stamp = now()
    job = await db.scalar(select(PushJob).where(PushJob.status == "pending", PushJob.next_attempt_at <= stamp)
        .order_by(PushJob.next_attempt_at).limit(1).with_for_update(skip_locked=True))
    if job is None:
        return False
    row = await db.get(PushSubscription, job.subscription_id)
    user = await db.get(User, job.user_id)
    if (row is None or user is None or row.user_id != job.user_id or row.auth_version != user.auth_version
        or user.account_status in {"banned", "suspended"} or aware(job.created_at) + timedelta(hours=12) <= stamp
        or (job.category != "test" and not getattr(row, job.category, False))):
        job.status = "cancelled"
        return True
    code = await asyncio.to_thread(send_push, row, job)
    job.attempts += 1
    logger.info("Web Push delivery job=%s category=%s attempt=%s provider_status=%s",
                job.id, job.category, job.attempts, code)
    if code >= 300:
        logger.warning("Web Push provider did not accept job=%s status=%s", job.id, code)
    if 200 <= code < 300:
        job.status = "sent"
    elif code in {404, 410}:
        # Explicitly purge outstanding jobs too (SQLite without FK cascades).
        await db.execute(delete(PushJob).where(PushJob.subscription_id == row.id))
        await db.delete(row)
    elif code == 429 or code >= 500:
        if job.attempts >= 5:
            job.status = "failed"
        else:
            job.next_attempt_at = stamp + timedelta(seconds=30 * 2 ** job.attempts)
    else:
        job.status = "failed"
    return True


async def push_loop():
    from app.database.session import get_session_factory
    global _schema_ready
    last_cleanup = None
    try:
        while True:
            if not configured():
                _schema_ready = False
                await asyncio.sleep(10)
                continue
            try:
                factory = get_session_factory()
                if not _schema_ready:
                    async with factory() as db:
                        await db.execute(select(PushSubscription.id).limit(1))
                        await db.execute(select(PushJob.id).limit(1))
                    _schema_ready = True
                if last_cleanup is None or now() - last_cleanup > timedelta(hours=6):
                    # Maintenance failures must never prevent queued device delivery.
                    last_cleanup = now()
                    try:
                        async with factory() as db:
                            from app.services.rent_service import reminders
                            await reminders(db)
                            await db.execute(delete(PushJob).where(PushJob.created_at < now() - timedelta(days=7)))
                            await db.commit()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("Web Push maintenance failed (%s); delivery continues", type(exc).__name__)
                async with factory() as db:
                    worked = await deliver_one(db)
                    await db.commit()
                if not worked:
                    await asyncio.sleep(3)
            except asyncio.CancelledError:
                raise
            except Exception:
                _schema_ready = False
                logger.warning("Web Push delivery unavailable; check migration and database")
                await asyncio.sleep(15)
    finally:
        _schema_ready = False
