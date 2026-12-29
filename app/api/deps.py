from __future__ import annotations

from fastapi import Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError, UnauthorizedError
from app.core.security import decode_access_token
from app.database.session import get_db
from app.models.user import User


async def get_current_user(
    request: Request = None,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise UnauthorizedError("Missing bearer token")
    token = authorization.split(" ", 1)[1].strip()
    try:
        payload = decode_access_token(token)
    except Exception as exc:  # noqa: BLE001
        raise UnauthorizedError("Invalid or expired token") from exc
    if payload.get("type") != "access":
        raise UnauthorizedError("Invalid token type")
    user_id = payload.get("sub")
    if not user_id:
        raise UnauthorizedError("Invalid token subject")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise UnauthorizedError("User not found")
    if payload.get("ver", 0) != user.auth_version:
        raise UnauthorizedError("Session expired; sign in again")
    from app.services.account_status import ensure_can_authenticate, ensure_write_allowed

    ensure_can_authenticate(user)
    if request:
        ensure_write_allowed(user, request.method)
    if user.role == "landlord" and request and request.method not in ("GET", "HEAD", "OPTIONS"):
        route = request.scope["route"].path
        if "/notifications/push/" not in route and not route.endswith(("/support/tickets", "/password/change", "/email/preferences", "/email/resend", "/read", "/appeal", "/me/journey-guide")):
            from app.services.rental_safety import ensure_active
            await ensure_active(db, user.id)
    return user


def require_roles(*roles: str):
    async def _dep(user: User = Depends(get_current_user)) -> User:
        if user.role not in roles and user.role != "admin":
            raise ForbiddenError(f"Requires one of: {', '.join(roles)}")
        return user

    return _dep
