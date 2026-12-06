from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_roles
from app.database.session import get_db
from app.models.user import User
from app.schemas.auth import UserPublic
from app.services import admin_service

router = APIRouter(prefix="/admin", tags=["admin"])


class StatusBody(BaseModel):
    status: str
    reason: str | None = None


class VerificationBody(BaseModel):
    verification_status: str


@router.get("/stats")
async def stats(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("admin")),
):
    return await admin_service.dashboard_stats(db, user=user)


@router.get("/users", response_model=list[UserPublic])
async def users(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("admin")),
):
    rows = await admin_service.list_users(db, user=user)
    return [UserPublic.model_validate(u) for u in rows]


@router.post("/users/{user_id}/status", response_model=UserPublic)
async def set_status(
    user_id: str,
    body: StatusBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    u = await admin_service.set_user_status(
        db, admin=admin, user_id=user_id, status=body.status, reason=body.reason
    )
    return UserPublic.model_validate(u)


@router.post("/users/{user_id}/verification", response_model=UserPublic)
async def set_verification(
    user_id: str,
    body: VerificationBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    u = await admin_service.set_verification(
        db, admin=admin, user_id=user_id, verification_status=body.verification_status
    )
    return UserPublic.model_validate(u)


@router.post("/inspectors/{user_id}/activate", response_model=UserPublic)
async def activate_inspector(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    u = await admin_service.activate_inspector(db, admin=admin, user_id=user_id)
    return UserPublic.model_validate(u)
