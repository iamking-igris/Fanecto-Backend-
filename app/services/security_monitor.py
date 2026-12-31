"""Shared, atomic auth rate limits and privacy-preserving aggregate monitoring.

Do not accept raw forwarding headers: request.client must be provided by the
server's trusted proxy configuration. No emails, IPs, tokens or URLs are
stored in security events.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from time import time

from fastapi import Request
from sqlalchemy import case, delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.config import get_settings
from app.core.exceptions import FanectoError
from app.database.session import get_session_factory
from app.models.security_monitor import RateBucket, SecurityCounter

logger = logging.getLogger(__name__)

# Fixed windows; all attempted requests count, including valid credentials.
LIMITS = {
    "login": (40, 300),
    "register": (15, 600),
    "forgot": (15, 60),
    "reset": (20, 60),
    "verify": (20, 60),
    "google_start": (30, 60),
    "google_complete": (30, 60),
    "google_callback": (60, 60),
}
EVENTS = ("login_success", "login_failed", "login_throttled", "auth_throttled",
          "api_unauthorized", "api_forbidden", "api_throttled", "api_server_error")
HOUR = 3600
RETENTION = 7 * 24 * HOUR
# Bounded per-process cache of known exhausted windows; the database is the
# source of truth. Restarting a process cannot reset database reservations.
_blocked: dict[tuple[str, int], int] = {}
_pending: dict[tuple[int, str], tuple[int, int]] = {}


def _fingerprint(*parts: str) -> str:
    data = "\0".join(("fanecto-security-rate-v1", *parts)).encode()
    return hmac.new(get_settings().session_secret.encode(), data, hashlib.sha256).hexdigest()


def _insert(session, model):
    dialect = session.get_bind().dialect.name
    return (sqlite_insert if dialect == "sqlite" else pg_insert)(model)


def _blocked_until(key: str, start: int, end: int, now: int):
    if len(_blocked) >= 4096:
        for item in list(_blocked):
            if _blocked[item] <= now:
                del _blocked[item]
        if len(_blocked) >= 4096:
            return
    _blocked[key, start] = end


class RateLimited(FanectoError):
    def __init__(self, retry_after: int):
        super().__init__("Too many attempts. Please wait before trying again.",
                         status_code=429, code="rate_limited",
                         details={"retry_after": retry_after})
        self.retry_after = retry_after


async def reserve(request: Request, purpose: str, identity: str | None = None):
    source = request.client.host if request.client else "unknown"
    limit, window = LIMITS[purpose]
    rules = [(_fingerprint(purpose, "source", source), limit, window)]
    if purpose == "login" and identity:
        # Avoid relying on a single IP or a single account. The account-wide
        # ceiling is generous and expires automatically to avoid permanent lockout.
        normalized = identity.strip().lower()
        rules.extend([
            (_fingerprint(purpose, "pair", source, normalized), 8, 300),
            (_fingerprint(purpose, "account", normalized), 30, 300),
        ])
    now = int(time())
    factory = get_session_factory()
    async with factory() as db:
        retry_after = None
        for key, cap, duration in rules:
            start = now - now % duration
            end = start + duration
            if _blocked.get((key, start), 0) > now:
                retry_after = end - now
                break
            stmt = _insert(db, RateBucket).values(key=key, window_start=start, hits=1)
            stmt = stmt.on_conflict_do_update(
                index_elements=[RateBucket.key, RateBucket.window_start],
                set_={"hits": RateBucket.hits + 1},
                where=RateBucket.hits < cap,
            ).returning(RateBucket.hits)
            hits = (await db.execute(stmt)).scalar_one_or_none()
            if hits is None:
                _blocked_until(key, start, end, now)
                retry_after = end - now
                break
        # Separate transaction: failed credentials or a denied request must
        # never roll back a rate reservation.
        await db.commit()
    if retry_after is not None:
        raise RateLimited(max(1, retry_after))


def observe(path: str, status: int):
    prefix = get_settings().api_prefix.rstrip("/")
    if not path.startswith(prefix + "/"):
        return
    relative = path[len(prefix):].rstrip("/")
    event = None
    if relative == "/auth/login":
        if status == 429:
            event = "login_throttled"
        elif status in (401, 403):
            event = "login_failed"
        elif 200 <= status < 300:
            event = "login_success"
    if event is None:
        if status == 429:
            event = "auth_throttled" if relative.startswith("/auth/") else "api_throttled"
        elif status == 401:
            event = "api_unauthorized"
        elif status == 403:
            event = "api_forbidden"
        elif status >= 500:
            event = "api_server_error"
    if event is None:
        return
    now = int(time())
    key = (now - now % HOUR, event)
    count, _ = _pending.get(key, (0, now))
    # A long DB outage cannot grow the in-memory queue without bound.
    if len(_pending) < 192 or key in _pending:
        _pending[key] = (count + 1, now)


async def flush() -> bool:
    if not _pending:
        return True
    batch = dict(_pending)
    _pending.clear()
    try:
        async with get_session_factory()() as db:
            for (hour, event), (count, seen) in sorted(batch.items()):
                stmt = _insert(db, SecurityCounter).values(hour=hour, event=event, count=count, last_seen=seen)
                stmt = stmt.on_conflict_do_update(
                    index_elements=[SecurityCounter.hour, SecurityCounter.event],
                    set_={"count": SecurityCounter.count + count,
                          "last_seen": case(
                              (SecurityCounter.last_seen < seen, seen), else_=SecurityCounter.last_seen)},
                )
                await db.execute(stmt)
            await db.commit()
        count = sum(n for (_, event), (n, _) in batch.items() if event in ("login_failed", "login_throttled"))
        if count >= 10:
            logger.warning("Security activity spike: failed_or_throttled_logins=%s", count)
        return True
    except Exception:
        # Avoid exposing sensitive parameters or tracebacks in monitoring logs.
        logger.warning("Security counter flush failed")
        for key, (count, seen) in batch.items():
            old, old_seen = _pending.get(key, (0, 0))
            if len(_pending) < 192 or key in _pending:
                _pending[key] = (old + count, max(seen, old_seen))
        return False


async def monitor_loop():
    last_cleanup = 0
    try:
        while True:
            await asyncio.sleep(10)
            await flush()
            now = int(time())
            if now - last_cleanup >= HOUR:
                try:
                    async with get_session_factory()() as db:
                        await db.execute(delete(RateBucket).where(RateBucket.window_start < now - 3600))
                        await db.execute(delete(SecurityCounter).where(SecurityCounter.hour < now - RETENTION))
                        await db.commit()
                    last_cleanup = now
                except Exception:
                    logger.warning("Security counter cleanup failed")
    finally:
        await flush()


async def summary(db):
    fresh = await flush()
    now = int(time())
    current_hour = now - now % HOUR
    cutoff = current_hour - 23 * HOUR
    rows = list(await db.scalars(select(SecurityCounter).where(SecurityCounter.hour >= current_hour - 167 * HOUR)
                                 .order_by(SecurityCounter.hour.desc())))
    totals = {event: 0 for event in EVENTS}
    hourly = {hour: {event: 0 for event in EVENTS} for hour in range(cutoff, current_hour + 1, HOUR)}
    recent = {}
    for row in rows:
        if row.event not in totals:
            continue
        if row.hour >= cutoff:
            totals[row.event] += row.count
            if row.hour in hourly:
                hourly[row.hour][row.event] += row.count
        recent[row.event] = max(recent.get(row.event, 0), row.last_seen)
    return {"generated_at": now, "window_start": cutoff, "totals": totals,
            "monitor_status": "active" if fresh else "degraded",
            "hourly": [{"hour": hour, **counts} for hour, counts in hourly.items()],
            "last_seen": recent,
            "alert": "elevated" if totals["login_failed"] + totals["login_throttled"] >= 20 else "normal"}
