from fastapi import APIRouter, Depends, Request, Response
from time import monotonic
import asyncio
from collections import defaultdict, deque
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
    PasswordForgotRequest, PasswordResetRequest, EmailVerifyRequest, EmailPreferencesRequest,
    ProfileUpdate,
    RegisterRequest,
    TokenResponse,
    UserPublic,
)
from app.services import auth_service, journey_guide
from app.services.journey_guide import GuideAdvance, GuideStatus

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


@router.get("/me/journey-guide", response_model=GuideStatus)
async def get_journey_guide(
    response: Response, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
) -> GuideStatus:
    response.headers["Cache-Control"] = "no-store"
    return await journey_guide.get_status(db, user)


@router.post("/me/journey-guide", response_model=GuideStatus)
async def advance_journey_guide(
    body: GuideAdvance, response: Response, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
) -> GuideStatus:
    result = await journey_guide.advance(db, user, body)
    # Commit before returning acknowledgement so the client never unlocks the
    # dashboard on a progress response that subsequently fails to persist.
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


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
    if "avatar_object_key" in updates:
        from app.services.image_variants import apply_variants_to_avatar

        await apply_variants_to_avatar(user)
    await db.flush()
    return UserPublic.model_validate(user)


@router.post("/me/identity-verification", response_model=UserPublic)
async def identity_verification(
    body: IdentityVerificationRequest | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> UserPublic:
    # The old single-document route cannot satisfy the new role-specific policy.
    from app.services.trust import ROLES
    if user.role in ROLES:
        raise ConflictError("Use Settings → Trust & verification to submit the required evidence.")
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


# Bounded per-client request limiter complements durable account-level cooldown.
_reset_requests: dict[str, deque] = defaultdict(deque)

def _allow_request(request: Request, purpose: str) -> bool:
    key = purpose + ":" + (request.client.host if request.client else "unknown")
    stamp = monotonic()
    if len(_reset_requests) >= 4096:
        for old_key in list(_reset_requests):
            if not _reset_requests[old_key] or _reset_requests[old_key][-1] < stamp - 60:
                del _reset_requests[old_key]
        if len(_reset_requests) >= 4096 and key not in _reset_requests:
            return False
    recent = _reset_requests[key]
    while recent and recent[0] < stamp - 60:
        recent.popleft()
    if len(recent) >= 30:
        return False
    recent.append(stamp)
    return True


@router.post("/password/forgot")
async def forgot_password(body: PasswordForgotRequest, request: Request, db: AsyncSession = Depends(get_db)):
    from app.services.email_delivery import request_reset
    started = monotonic()
    if not _allow_request(request, "forgot"):
        from app.core.exceptions import FanectoError
        raise FanectoError("Too many requests. Please try again in a minute.", status_code=429)
    await request_reset(db, str(body.email))
    # No provider round-trip or fast account-specific response.
    await asyncio.sleep(max(0, 0.2 - (monotonic() - started)))
    return {"ok": True, "message": "Password recovery request received. Check your inbox and spam folder."}


@router.post("/password/reset")
async def reset_password(body: PasswordResetRequest, request: Request, db: AsyncSession = Depends(get_db)):
    from app.services.email_delivery import consume_link
    if not _allow_request(request, "reset"):
        from app.core.exceptions import FanectoError
        raise FanectoError("Try again later.", status_code=429)
    await consume_link(db, body.token, "reset", body.new_password)
    return {"ok": True}


@router.post("/email/verify")
async def verify_email(body: EmailVerifyRequest, request: Request, db: AsyncSession = Depends(get_db)):
    from app.services.email_delivery import consume_link
    if not _allow_request(request, "verify"):
        from app.core.exceptions import FanectoError
        raise FanectoError("Try again later.", status_code=429)
    await consume_link(db, body.token, "verify")
    return {"ok": True}


@router.post("/email/resend")
async def resend_verification(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    from app.services.email_delivery import issue_link
    from app.integrations.email.factory import email_ready
    from app.core.exceptions import FanectoError
    if not email_ready():
        raise FanectoError("Email verification is temporarily unavailable.", status_code=503)
    if not user.email_verified_at:
        user = await db.get(User, user.id, with_for_update=True, populate_existing=True)
        if not user.email_verified_at:
            await issue_link(db, user, "verify")
    return {"ok": True}


@router.get("/email/preferences")
async def email_preferences(user: User = Depends(get_current_user)):
    from app.integrations.email.factory import email_ready
    return {"enabled": user.email_updates, "verified": user.email_verified_at is not None, "available": email_ready()}


@router.put("/email/preferences")
async def update_email_preferences(body: EmailPreferencesRequest, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    user.email_updates = body.enabled
    await db.flush()
    return await email_preferences(user)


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
