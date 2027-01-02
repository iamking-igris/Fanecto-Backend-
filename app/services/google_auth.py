"""Browser-bound Google sign-in and explicit existing-account linking."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlencode
import hmac
import re
import secrets

from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import create_access_token, hash_token, verify_password
from app.integrations.google import oauth
from app.models.google_oauth import GoogleOAuthFlow
from app.models.platform import AuditLog
from app.models.user import OAuthAccount, User
from app.schemas.auth import UserPublic
from app.services.account_status import ensure_can_authenticate
from app.services.auth_service import PUBLIC_REGISTER_ROLES
from app.services.platform_settings import registration_block
from app.core.exceptions import ForbiddenError


class GoogleStart(BaseModel):
    intent: Literal["login", "register"]
    role: str | None = Field(default=None, max_length=32)
    browser_challenge: str = Field(pattern=r"^[0-9a-f]{64}$")


class GoogleComplete(BaseModel):
    handoff: str = Field(min_length=32, max_length=100)
    browser_verifier: str = Field(pattern=r"^[0-9a-f]{64}$")
    password: str | None = Field(default=None, max_length=128)
    phone: str | None = Field(default=None, max_length=32)


def now():
    return datetime.now(timezone.utc)


def frontend_redirect(**params):
    # Configured origin only; never allow a user-supplied return URL.
    target = get_settings().frontend_url.rstrip("/") + "/auth/callback"
    return RedirectResponse(target + "#" + urlencode(params), status_code=303, headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    })


async def start(db: AsyncSession, body: GoogleStart):
    if not oauth.configured():
        return {"configured": False, "message": "Google sign-in is temporarily unavailable."}
    if body.intent == "register" and body.role not in PUBLIC_REGISTER_ROLES:
        return {"configured": False, "message": "Choose a valid account type."}
    if body.intent == "register":
        blocked = await registration_block(db, body.role)
        if blocked == "signups_closed":
            return {"configured": False, "message": "New sign-ups are paused. Existing accounts can still sign in."}
        if blocked == "role_signups_closed":
            return {"configured": False, "message": "Apartment seeker registration is not open yet. Existing accounts can still sign in."}
    await db.execute(delete(GoogleOAuthFlow).where(GoogleOAuthFlow.expires_at <= now()))
    flow = oauth.build_google_auth_start()
    db.add(GoogleOAuthFlow(
        state_hash=hash_token(flow.state), browser_hash=body.browser_challenge,
        pkce_verifier=flow.code_verifier, nonce=flow.nonce,
        intent=body.intent, role=body.role if body.intent == "register" else None,
        stage="pending", attempts=0, expires_at=now() + timedelta(minutes=10),
    ))
    await db.commit()
    return {"configured": True, "authorization_url": flow.authorization_url}


async def callback(db: AsyncSession, code: str | None, state: str | None, error: str | None):
    if not oauth.configured():
        return frontend_redirect(error="not_configured")
    if not state or len(state) > 128:
        return frontend_redirect(error="state_mismatch")
    # Claim state exactly once across instances before contacting Google.
    result = await db.execute(update(GoogleOAuthFlow).where(
        GoogleOAuthFlow.state_hash == hash_token(state), GoogleOAuthFlow.stage == "pending",
        GoogleOAuthFlow.expires_at > now(),
    ).values(stage="exchanging").returning(GoogleOAuthFlow.pkce_verifier, GoogleOAuthFlow.nonce))
    claimed = result.first()
    if not claimed:
        return frontend_redirect(error="state_mismatch")
    await db.execute(update(GoogleOAuthFlow).where(GoogleOAuthFlow.state_hash == hash_token(state)).values(pkce_verifier=None, nonce=None))
    await db.commit()
    if error or not code or len(code) > 4096:
        await db.execute(delete(GoogleOAuthFlow).where(GoogleOAuthFlow.state_hash == hash_token(state)))
        return frontend_redirect(error="access_denied" if error else "google_failed")
    try:
        claims = await oauth.exchange_google_code(code=code, code_verifier=claimed[0], nonce=claimed[1])
    except oauth.GoogleOAuthError:
        await db.execute(delete(GoogleOAuthFlow).where(GoogleOAuthFlow.state_hash == hash_token(state)))
        return frontend_redirect(error="google_failed")
    handoff = secrets.token_urlsafe(32)
    updated = await db.execute(update(GoogleOAuthFlow).where(
        GoogleOAuthFlow.state_hash == hash_token(state), GoogleOAuthFlow.stage == "exchanging",
        GoogleOAuthFlow.expires_at > now(),
    ).values(stage="ready", claims=claims, handoff_hash=hash_token(handoff), expires_at=now() + timedelta(minutes=5)))
    await db.commit()
    return frontend_redirect(handoff=handoff) if updated.rowcount == 1 else frontend_redirect(error="state_mismatch")


async def destroy(db: AsyncSession, flow: GoogleOAuthFlow, status: str):
    await db.delete(flow)
    await db.commit()
    return {"status": status}


async def complete(db: AsyncSession, body: GoogleComplete):
    # Both one-time handoff AND the originating tab's verifier are required.
    flow = await db.scalar(select(GoogleOAuthFlow).where(
        GoogleOAuthFlow.handoff_hash == hash_token(body.handoff), GoogleOAuthFlow.stage == "ready",
        GoogleOAuthFlow.expires_at > now(),
    ).with_for_update())
    if not flow or not hmac.compare_digest(flow.browser_hash, hash_token(body.browser_verifier)):
        return {"status": "expired"}
    claims = flow.claims
    if not claims:
        return await destroy(db, flow, "expired")
    link = await db.scalar(select(OAuthAccount).where(OAuthAccount.provider == "google", OAuthAccount.provider_subject == claims["sub"]))
    user = await db.get(User, link.user_id, with_for_update=True) if link else await db.scalar(
        select(User).where(User.email == claims["email"]).with_for_update())
    if user:
        # Admin authentication remains password-only. OAuth cannot grant or
        # switch roles, undo bans, or approve identity checks.
        try:
            ensure_can_authenticate(user)
        except ForbiddenError:
            return await destroy(db, flow, "blocked")
        if user.role == "admin":
            return await destroy(db, flow, "admin_password")
        if not link:
            other = await db.scalar(select(OAuthAccount.id).where(OAuthAccount.user_id == user.id, OAuthAccount.provider == "google").limit(1))
            if other or not user.password_hash:
                return await destroy(db, flow, "link_unavailable")
            if body.password is None:
                return {"status": "link_required"}
            if not verify_password(body.password, user.password_hash):
                flow.attempts += 1
                if flow.attempts >= 5:
                    return await destroy(db, flow, "expired")
                await db.commit()
                return {"status": "invalid_password"}
            db.add(OAuthAccount(user_id=user.id, provider="google", provider_subject=claims["sub"], email=claims["email"]))
            db.add(AuditLog(actor_id=user.id, action="auth.google_link", target=user.id))
            from app.services.email_delivery import enqueue
            enqueue(db, user.id, "security", "Google sign-in connected", "A Google account was linked to your Fanecto account. If you did not do this, contact support.", "/login")
    else:
        if link:
            return await destroy(db, flow, "link_unavailable")
        if flow.intent != "register":
            return await destroy(db, flow, "registration_required")
        if flow.role not in PUBLIC_REGISTER_ROLES:
            return await destroy(db, flow, "signups_closed")
        blocked = await registration_block(db, flow.role)
        if blocked:
            return await destroy(db, flow, blocked)
        # Match the existing signup UI's telephone requirement.
        if body.phone is None:
            return {"status": "profile_required"}
        phone = body.phone.strip()
        if not re.fullmatch(r"[+0-9() .-]{6,32}", phone) or not 6 <= sum(c.isdigit() for c in phone) <= 15:
            return {"status": "invalid_phone"}
        user = User(email=claims["email"], password_hash=None, role=flow.role,
                    display_name=claims["name"] or claims["first_name"] or claims["email"].split("@")[0][:200],
                    first_name=claims["first_name"] or None, last_name=claims["last_name"] or None,
                    phone=phone, account_status="active", verification_status="unverified",
                    inspector_activated=False, email_verified_at=now() if claims["email_authoritative"] else None)
        db.add(user)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            return {"status": "retry"}
        db.add(OAuthAccount(user_id=user.id, provider="google", provider_subject=claims["sub"], email=claims["email"]))
        from app.services.email_delivery import enqueue, issue_link
        if user.email_verified_at:
            enqueue(db, user.id, "security", "Welcome to Fanecto", "Your Fanecto account is ready. Sign in with Google to get started.", "/login")
        else:
            await issue_link(db, user, "verify", welcome=True)
    # Commit account, identity link, and consumption atomically before issuing
    # a session. Unique constraints protect concurrent registration/linking.
    await db.delete(flow)
    try:
        await db.flush()
        if user.created_at is None:
            await db.refresh(user, attribute_names=["created_at"])
        response = UserPublic.model_validate(user).model_dump(mode="json")
        token = create_access_token(user_id=user.id, role=user.role, extra={"ver": user.auth_version})
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {"status": "retry"}
    return {"status": "authenticated", "access_token": token, "token_type": "bearer", "user": response}


async def cleanup_expired_flows():
    """Discard temporary identity information even when no new login occurs."""
    from app.database.session import get_session_factory
    logger = logging.getLogger(__name__)
    while True:
        try:
            async with get_session_factory()() as db:
                await db.execute(delete(GoogleOAuthFlow).where(GoogleOAuthFlow.expires_at <= now()))
                await db.commit()
        except Exception:
            logger.warning("Google OAuth temporary-state cleanup failed")
        await asyncio.sleep(60)
