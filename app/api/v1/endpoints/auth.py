from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.exceptions import ConflictError, ValidationAppError
from app.database.session import get_db
from app.integrations.google.oauth import build_google_auth_start
from app.models.user import User
from app.schemas.auth import (
    IdentityVerificationRequest,
    LoginRequest,
    PasswordChangeRequest,
    PasswordChangeResponse,
    ProfileUpdate,
    RegisterRequest,
    TokenResponse,
    UserPublic,
)
from app.services import auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=TokenResponse)
async def register(body: RegisterRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    return await auth_service.register_user(db, body)


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    return await auth_service.login_user(db, body)


@router.get("/me", response_model=UserPublic)
async def me(user: User = Depends(get_current_user)) -> UserPublic:
    return UserPublic.model_validate(user)


@router.patch("/me", response_model=UserPublic)
async def update_me(
    body: ProfileUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> UserPublic:
    # exclude_unset: only fields the client actually sent are applied.
    # ProfileUpdate simply does not contain role/email/status fields, so they
    # can never be set here (unknown keys are ignored by pydantic).
    updates = body.model_dump(exclude_unset=True)
    fee_min = updates["inspector_fee_min"] if "inspector_fee_min" in updates else user.inspector_fee_min
    fee_max = updates["inspector_fee_max"] if "inspector_fee_max" in updates else user.inspector_fee_max
    if fee_min is not None and fee_max is not None and fee_min > fee_max:
        raise ValidationAppError(
            "inspector_fee_min must be less than or equal to inspector_fee_max"
        )
    if "service_areas" in updates:
        if user.role != "agent":
            raise ValidationAppError("Only agents can update service_areas on this profile")
        user.service_areas = updates.pop("service_areas") or []
    for field, value in updates.items():
        setattr(user, field, value)
    await db.flush()
    return UserPublic.model_validate(user)


@router.post("/me/identity-verification", response_model=UserPublic)
async def identity_verification(
    body: IdentityVerificationRequest | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> UserPublic:
    if user.verification_status == "verified":
        raise ConflictError("Already verified")
    updates = {} if body is None else body.model_dump(exclude_unset=True)
    if "document_object_key" in updates:
        key = updates["document_object_key"]
        user.identity_document_object_key = (
            None if key is None else auth_service.validated_identity_document_key(key, user)
        )
    if "document_label" in updates:
        user.identity_document_label = updates["document_label"]
    user.verification_status = "pending"
    await db.flush()
    return UserPublic.model_validate(user)


@router.post("/password/change", response_model=PasswordChangeResponse)
async def change_password(
    body: PasswordChangeRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> PasswordChangeResponse:
    return await auth_service.change_password(db, user, body)


@router.get("/google")
async def google_start() -> dict:
    start = build_google_auth_start()
    if not start.configured:
        return {
            "configured": False,
            "message": "GOOGLE_CLIENT_ID not set. Add credentials, then restart.",
        }
    return {
        "configured": True,
        "authorization_url": start.authorization_url,
        "state": start.state,
        "code_verifier": start.code_verifier,
        "note": "Store state+verifier server-side in production; do not trust frontend-only storage.",
    }


@router.get("/google/callback")
async def google_callback(code: str | None = None, state: str | None = None, error: str | None = None) -> dict:
    """
    Google OAuth callback placeholder.
    Store state+code_verifier server-side, then call exchange_google_code.
    Until GOOGLE_CLIENT_* is set, this returns a clear configuration message.
    """
    from app.core.config import get_settings
    settings = get_settings()
    if error:
        return {"ok": False, "error": error}
    if not settings.google_client_id or not settings.google_client_secret:
        return {
            "ok": False,
            "configured": False,
            "message": "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env, then restart.",
        }
    if not code:
        return {"ok": False, "message": "Missing authorization code"}
    return {
        "ok": False,
        "configured": True,
        "message": "Google credentials present. Wire session-backed state/verifier store, then call exchange_google_code and issue Fanecto JWT.",
        "received_state": state,
        "code_present": True,
    }
