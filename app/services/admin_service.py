from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError, NotFoundError
from app.models.inspection import Inspection
from app.models.payment import Payment
from app.models.platform import AuditLog
from app.models.property import Property
from app.models.user import User


def _require_admin(user: User) -> None:
    if user.role != "admin":
        raise ForbiddenError("Admin only")


async def dashboard_stats(db: AsyncSession, *, user: User) -> dict:
    _require_admin(user)
    users = await db.scalar(select(func.count()).select_from(User))
    props = await db.scalar(select(func.count()).select_from(Property))
    inspections = await db.scalar(select(func.count()).select_from(Inspection))
    payments = await db.scalar(select(func.count()).select_from(Payment))
    return {
        "users": users or 0,
        "properties": props or 0,
        "inspections": inspections or 0,
        "payments": payments or 0,
    }


async def list_audit_logs(db: AsyncSession, *, user: User, limit: int = 100) -> list[AuditLog]:
    _require_admin(user)
    result = await db.execute(
        select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
    )
    return list(result.scalars().all())


async def list_users(db: AsyncSession, *, user: User, limit: int = 100) -> list[User]:
    _require_admin(user)
    result = await db.execute(select(User).order_by(User.created_at.desc()).limit(limit))
    return list(result.scalars().all())


async def set_user_status(
    db: AsyncSession,
    *,
    admin: User,
    user_id: str,
    status: str,
    reason: str | None = None,
) -> User:
    _require_admin(admin)
    target = await db.get(User, user_id)
    if not target:
        raise NotFoundError("User not found")
    if target.role == "admin":
        raise ForbiddenError("Administrator accounts cannot be modified here")
    if status not in {"active", "suspended", "restricted", "banned"}:
        raise ForbiddenError("Invalid status")
    if admin.id == user_id:
        raise ForbiddenError("You cannot change your own account status")
    target.account_status = status
    if status == "active":
        target.suspended_until = None
        target.status_reason = None
    elif reason:
        target.status_reason = reason
    if status in {"suspended", "banned"}:
        from app.services.admin_moderation import revoke_sessions

        await revoke_sessions(db, target.id)
    db.add(
        AuditLog(
            actor_id=admin.id,
            action=f"user.status.{status}",
            target=user_id,
            reason=reason,
        )
    )
    await db.flush()
    return target


async def set_verification(
    db: AsyncSession,
    *,
    admin: User,
    user_id: str,
    verification_status: str,
) -> User:
    _require_admin(admin)
    target = await db.get(User, user_id)
    if not target:
        raise NotFoundError("User not found")
    from app.services.trust import ROLES
    if target.role in ROLES:
        raise ForbiddenError("Use the Trust & verification review queue to change verification.")
    target.verification_status = verification_status
    if verification_status == "verified" and target.role == "inspector":
        target.inspector_activated = True
    db.add(
        AuditLog(
            actor_id=admin.id,
            action="user.verification",
            target=user_id,
            reason=verification_status,
        )
    )
    await db.flush()
    return target


async def activate_inspector(db: AsyncSession, *, admin: User, user_id: str) -> User:
    _require_admin(admin)
    target = await db.get(User, user_id)
    if not target or target.role != "inspector":
        raise NotFoundError("Inspector not found")
    from app.services.trust import approved
    if not await approved(db, target):
        raise ForbiddenError("Approve identity and confirm training in Trust & verification first.")
    target.inspector_activated = True
    target.verification_status = "verified"
    db.add(AuditLog(actor_id=admin.id, action="inspector.activate", target=user_id))
    await db.flush()
    return target
