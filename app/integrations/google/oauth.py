from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

from app.core.config import get_settings
from app.core.exceptions import ValidationAppError
from app.core.security import generate_oauth_state, generate_pkce_verifier, pkce_challenge


@dataclass(frozen=True)
class GoogleAuthStart:
    authorization_url: str
    state: str
    code_verifier: str
    configured: bool


def build_google_auth_start() -> GoogleAuthStart:
    settings = get_settings()
    if not settings.google_client_id:
        return GoogleAuthStart(
            authorization_url="",
            state="",
            code_verifier="",
            configured=False,
        )
    state = generate_oauth_state()
    verifier = generate_pkce_verifier()
    challenge = pkce_challenge(verifier)
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "online",
        "prompt": "select_account",
    }
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)
    return GoogleAuthStart(
        authorization_url=url,
        state=state,
        code_verifier=verifier,
        configured=True,
    )


async def exchange_google_code(*, code: str, code_verifier: str) -> dict:
    """
    Exchange authorization code for tokens and return verified claims.
    Requires live Google credentials + httpx call; raises if not configured.
    """
    settings = get_settings()
    if not settings.google_client_id or not settings.google_client_secret:
        raise ValidationAppError("Google OAuth is not configured")

    import httpx

    async with httpx.AsyncClient(timeout=20) as client:
        token_res = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "code": code,
                "code_verifier": code_verifier,
                "grant_type": "authorization_code",
                "redirect_uri": settings.google_redirect_uri,
            },
        )
        token_res.raise_for_status()
        tokens = token_res.json()
        # Prefer userinfo endpoint with access token
        userinfo = await client.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        userinfo.raise_for_status()
        claims = userinfo.json()
        claims["_tokens"] = {"id_token": tokens.get("id_token")}
        return claims
