"""Account standing checks shared by login and authenticated requests."""
from __future__ import annotations

from datetime import datetime, timezone

from app.core.exceptions import ForbiddenError
from app.models.user import User

BLOCKED_STATUSES = frozenset({"suspended", "banned"})
WRITE_BLOCKED_STATUSES = frozenset({"suspended", "banned"})
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def suspension_expired(user: User) -> bool:
    if user.account_status != "suspended":
        return False
    until = _aware(user.suspended_until)
    return until is not None and until <= utcnow()


def lift_expired_suspension(user: User) -> bool:
    """Restore access when a timed suspension has ended. Banned stays banned."""
    if not suspension_expired(user):
        return False
    user.account_status = "active"
    user.suspended_until = None
    user.status_reason = None
    return True


def blocked_message(user: User) -> str:
    if user.account_status == "banned":
        return "Account banned"
    return "Account suspended"


def ensure_can_authenticate(user: User) -> None:
    lift_expired_suspension(user)
    if user.account_status in BLOCKED_STATUSES:
        raise ForbiddenError(blocked_message(user))


def ensure_write_allowed(user: User, method: str) -> None:
    """Banned and suspended accounts cannot perform writes.

    Restricted accounts keep the existing per-route rules and are not
    blocked here.
    """
    if method.upper() in READ_METHODS:
        return
    if user.account_status in WRITE_BLOCKED_STATUSES:
        raise ForbiddenError(blocked_message(user))
