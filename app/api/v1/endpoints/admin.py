from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_roles
from app.database.session import get_db
from app.models.user import User
from app.schemas.auth import AdminUserPublic
from app.services import admin_service

router = APIRouter(prefix="/admin", tags=["admin"])


class StatusBody(BaseModel):
    status: str
    reason: str | None = None


class VerificationBody(BaseModel):
    verification_status: str


class AuditLogOut(BaseModel):
    """Stored audit_logs columns.

    The table has no actor_user_id, target_type, target_id, or JSON details
    column. `actor_id` is the acting user, `target` is a single string (today
    the affected user id), and `reason` is optional plain text.
    """

    id: str
    actor_id: str | None = None
    action: str
    target: str
    reason: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


@router.get("/stats")
async def stats(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("admin")),
):
    return await admin_service.dashboard_stats(db, user=user)


@router.get("/audit-logs", response_model=list[AuditLogOut])
async def audit_logs(
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("admin")),
):
    """Newest audit rows first. Admin only."""
    return await admin_service.list_audit_logs(db, user=user, limit=limit)


@router.get("/users", response_model=list[AdminUserPublic])
async def users(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("admin")),
):
    rows = await admin_service.list_users(db, user=user)
    return [AdminUserPublic.model_validate(u) for u in rows]


@router.post("/users/{user_id}/status", response_model=AdminUserPublic)
async def set_status(
    user_id: str,
    body: StatusBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    u = await admin_service.set_user_status(
        db, admin=admin, user_id=user_id, status=body.status, reason=body.reason
    )
    return AdminUserPublic.model_validate(u)


@router.post("/users/{user_id}/verification", response_model=AdminUserPublic)
async def set_verification(
    user_id: str,
    body: VerificationBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    u = await admin_service.set_verification(
        db, admin=admin, user_id=user_id, verification_status=body.verification_status
    )
    return AdminUserPublic.model_validate(u)


@router.post("/inspectors/{user_id}/activate", response_model=AdminUserPublic)
async def activate_inspector(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    u = await admin_service.activate_inspector(db, admin=admin, user_id=user_id)
    return AdminUserPublic.model_validate(u)
