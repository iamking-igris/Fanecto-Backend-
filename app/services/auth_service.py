from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ForbiddenError, UnauthorizedError, ValidationAppError
from app.core.permissions import Role
from app.core.security import create_access_token, hash_password, verify_password
from app.models.user import User
from app.schemas.auth import LoginRequest, RegisterRequest, TokenResponse, UserPublic

PUBLIC_REGISTER_ROLES = {
    Role.STUDENT.value,
    Role.SEEKER.value,
    Role.LANDLORD.value,
    Role.AGENT.value,
    Role.INSPECTOR.value,
}


async def register_user(db: AsyncSession, data: RegisterRequest) -> TokenResponse:
    role = data.role.strip().lower()
    if role not in PUBLIC_REGISTER_ROLES:
        raise ValidationAppError("Invalid role for registration")
    if role == Role.ADMIN.value:
        raise ForbiddenError("Cannot self-register as admin")

    existing = await db.execute(select(User).where(User.email == data.email.lower()))
    if existing.scalar_one_or_none():
        raise ConflictError("An account with this email already exists")

    user = User(
        email=data.email.lower(),
        password_hash=hash_password(data.password),
        role=role,
        display_name=f"{data.first_name.strip()} {data.last_name.strip()}".strip(),
        first_name=data.first_name.strip(),
        last_name=data.last_name.strip(),
        phone=data.phone,
        account_status="active",
        verification_status="unverified",
        inspector_activated=False if role == Role.INSPECTOR.value else False,
    )
    db.add(user)
    await db.flush()
    token = create_access_token(user_id=user.id, role=user.role)  # type: ignore[arg-type]
    return TokenResponse(access_token=token, user=UserPublic.model_validate(user))


async def login_user(db: AsyncSession, data: LoginRequest) -> TokenResponse:
    result = await db.execute(select(User).where(User.email == data.email.lower()))
    user = result.scalar_one_or_none()
    if not user or not user.password_hash or not verify_password(data.password, user.password_hash):
        raise UnauthorizedError("Invalid email or password")
    if user.account_status == "suspended":
        raise ForbiddenError("Account suspended")
    token = create_access_token(user_id=user.id, role=user.role)  # type: ignore[arg-type]
    return TokenResponse(access_token=token, user=UserPublic.model_validate(user))
