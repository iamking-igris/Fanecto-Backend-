from __future__ import annotations

from anyio import CapacityLimiter, to_thread
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictError,
    FanectoError,
    ForbiddenError,
    UnauthorizedError,
    ValidationAppError,
)
from app.core.permissions import Role
from app.core.security import create_access_token, hash_password, verify_password
from app.integrations.storage.purposes import InvalidObjectKey, parse_object_key
from app.models.user import User
from app.schemas.auth import (
    LoginRequest,
    PasswordChangeRequest,
    PasswordChangeResponse,
    RegisterRequest,
    TokenResponse,
    UserPublic,
)

# Argon2 work is intentionally bounded per worker and off the async event loop.
# A dummy hash makes unknown/OAuth-only accounts take the same verification path.
_PASSWORD_LIMITER = CapacityLimiter(2)
_DUMMY_HASH = hash_password("fanecto-dummy-verification-only-never-a-user-password")

PUBLIC_REGISTER_ROLES = {
    Role.STUDENT.value,
    Role.SEEKER.value,
    Role.LANDLORD.value,
    Role.AGENT.value,
    Role.INSPECTOR.value,
}


async def register_user(db: AsyncSession, data: RegisterRequest) -> TokenResponse:
    from app.services.platform_settings import registration_block

    role = data.role.strip().lower()
    blocked = await registration_block(db, role)
    if blocked == "signups_closed":
        raise ForbiddenError("New signups are currently disabled")
    if blocked == "role_signups_closed":
        raise ForbiddenError("Apartment seeker registration is not open yet")
    if role not in PUBLIC_REGISTER_ROLES:
        raise ValidationAppError("Invalid role for registration")
    if role == Role.ADMIN.value:
        raise ForbiddenError("Cannot self-register as admin")

    existing = await db.execute(select(User).where(User.email == data.email.lower()))
    if existing.scalar_one_or_none():
        raise ConflictError("An account with this email already exists")

    user = User(
        email=data.email.lower(),
        password_hash=await to_thread.run_sync(hash_password, data.password, limiter=_PASSWORD_LIMITER),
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
    from app.services.email_delivery import issue_link
    await issue_link(db, user, "verify", welcome=True)
    if user.created_at is None:
        await db.refresh(user, attribute_names=["created_at"])
    token = create_access_token(user_id=user.id, role=user.role, extra={"ver": user.auth_version})  # type: ignore[arg-type]
    return TokenResponse(access_token=token, user=UserPublic.model_validate(user))


async def login_user(db: AsyncSession, data: LoginRequest) -> TokenResponse:
    result = await db.execute(select(User).where(User.email == data.email.lower()))
    user = result.scalar_one_or_none()
    stored_hash = user.password_hash if user and user.password_hash else _DUMMY_HASH
    valid = await to_thread.run_sync(verify_password, data.password, stored_hash, limiter=_PASSWORD_LIMITER)
    if not user or not user.password_hash or not valid:
        raise UnauthorizedError("Invalid email or password")
    from app.services.account_status import ensure_can_authenticate

    ensure_can_authenticate(user)
    token = create_access_token(user_id=user.id, role=user.role, extra={"ver": user.auth_version})  # type: ignore[arg-type]
    return TokenResponse(access_token=token, user=UserPublic.model_validate(user))


def validated_identity_document_key(key: str, user: User) -> str:
    """Accept only an id_document object key owned by this user.

    Malformed keys and any other upload purpose are 422. A well-formed
    id_document key that belongs to someone else is 403.
    """
    try:
        parsed = parse_object_key(key)
    except InvalidObjectKey as exc:
        raise ValidationAppError(str(exc)) from None
    if parsed.purpose != "id_document":
        raise ValidationAppError("Identity document must be an id_document upload")
    if parsed.owner_id != user.id:
        raise ForbiddenError("Identity document must belong to the current user")
    return parsed.key


async def change_password(
    db: AsyncSession, user: User, data: PasswordChangeRequest
) -> PasswordChangeResponse:
    user = await db.get(User, user.id, with_for_update=True, populate_existing=True)
    if not user.password_hash or not verify_password(data.current_password, user.password_hash):
        raise FanectoError("Current password is incorrect")
    user.password_hash = hash_password(data.new_password)
    from app.services.email_delivery import enqueue, now
    from app.models.email import AccountEmailToken
    for token in await db.scalars(select(AccountEmailToken).where(AccountEmailToken.user_id == user.id, AccountEmailToken.purpose == "reset", AccountEmailToken.used_at.is_(None))):
        token.used_at = now()
    enqueue(db, user.id, "security", "Your Fanecto password was changed",
            "Your account password has been changed. If this was not you, contact Fanecto support.", "/login")
    await db.flush()
    return PasswordChangeResponse(ok=True)
