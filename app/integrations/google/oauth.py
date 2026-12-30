"""Google authorization-code flow. Provider tokens never leave the server."""
from __future__ import annotations

import hmac
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from pydantic import EmailStr, TypeAdapter

from app.core.config import get_settings
from app.core.security import generate_oauth_state, generate_pkce_verifier, pkce_challenge


class GoogleOAuthError(Exception):
    pass


@dataclass(frozen=True)
class GoogleAuthStart:
    authorization_url: str
    state: str
    code_verifier: str
    nonce: str


def configured() -> bool:
    settings = get_settings()
    if not (settings.google_client_id.strip() and settings.google_client_secret.strip()):
        return False
    try:
        frontend, callback = urlsplit(settings.frontend_url), urlsplit(settings.google_redirect_uri)
        def safe(url):
            return (not url.username and not url.password and not url.query and not url.fragment
                    and bool(url.hostname) and (url.scheme == "https" or
                    (settings.environment == "development" and url.scheme == "http" and
                     url.hostname in {"localhost", "127.0.0.1", "::1"})))
        return bool(safe(frontend) and frontend.path in ("", "/") and safe(callback)
                    and callback.path == settings.api_prefix.rstrip("/") + "/auth/google/callback")
    except ValueError:
        return False


def build_google_auth_start() -> GoogleAuthStart:
    settings = get_settings()
    state, verifier, nonce = generate_oauth_state(), generate_pkce_verifier(), generate_oauth_state()
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": pkce_challenge(verifier),
        "code_challenge_method": "S256",
        "access_type": "online",
        "prompt": "select_account",
    }
    return GoogleAuthStart("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params), state, verifier, nonce)


def checked_claims(encoded: str, jwks: dict, nonce: str, client_id: str) -> dict:
    """Verify Google ID token signature, issuer, audience, expiry and nonce."""
    try:
        header = jwt.get_unverified_header(encoded)
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise ValueError("wrong signing algorithm")
        key = next(k for k in jwks["keys"] if k.get("kid") == header["kid"] and k.get("kty") == "RSA")
        data = jwt.decode(
            encoded, jwt.PyJWK.from_dict(key).key, algorithms=["RS256"],
            audience=client_id, issuer=["accounts.google.com", "https://accounts.google.com"],
            options={"require": ["iss", "aud", "exp", "iat", "sub", "nonce"]}, leeway=30,
        )
        if not isinstance(data["nonce"], str) or not hmac.compare_digest(data["nonce"], nonce):
            raise ValueError("nonce mismatch")
        if data.get("azp", client_id) != client_id or data["aud"] != client_id:
            raise ValueError("wrong audience")
        if data.get("email_verified") is not True:
            raise ValueError("email not verified")
        subject = data["sub"]
        if not isinstance(subject, str) or not 1 <= len(subject) <= 255:
            raise ValueError("invalid subject")
        email = str(TypeAdapter(EmailStr).validate_python(data["email"])).lower()
        def clean(key, length):
            value = data.get(key)
            return " ".join(value.split())[:length] if isinstance(value, str) else ""
        return {
            "sub": subject, "email": email, "name": clean("name", 200),
            "first_name": clean("given_name", 100), "last_name": clean("family_name", 100),
            # Google is authoritative for Gmail or a verified Workspace identity.
            "email_authoritative": email.endswith("@gmail.com") or bool(clean("hd", 253)),
        }
    except Exception:
        raise GoogleOAuthError("Invalid Google identity") from None


async def exchange_google_code(*, code: str, code_verifier: str, nonce: str) -> dict:
    settings = get_settings()
    if not configured():
        raise GoogleOAuthError("Google sign-in not configured")
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=False) as client:
            token_res = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "code": code, "code_verifier": code_verifier,
                    "grant_type": "authorization_code", "redirect_uri": settings.google_redirect_uri,
                },
            )
            token_res.raise_for_status()
            encoded = token_res.json()["id_token"]
            keys = await client.get("https://www.googleapis.com/oauth2/v3/certs")
            keys.raise_for_status()
            return checked_claims(encoded, keys.json(), nonce, settings.google_client_id)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, GoogleOAuthError):
        raise GoogleOAuthError("Google sign-in could not be verified") from None
