"""Offline OAuth integration tests using synthetic claims/keys only."""
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.config import get_settings
from app.core.security import hash_token
from app.integrations.google import oauth
from test_frontend_contract import _auth, _db_exec, _register

ROOT = "/api/v1/auth/google"


@pytest.fixture
def google(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "synthetic-client.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "synthetic-test-only")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://api.example.test/api/v1/auth/google/callback")
    monkeypatch.setenv("FRONTEND_URL", "https://fanecto.com")
    get_settings.cache_clear()
    claims = {"sub": uuid.uuid4().hex, "email": f"{uuid.uuid4().hex}@gmail.com", "name": "Test Account",
              "first_name": "Test", "last_name": "Account", "email_authoritative": True}
    async def exchange(*, code, code_verifier, nonce):
        assert code == "synthetic-google-code"
        assert len(code_verifier) >= 43 and nonce
        return dict(claims)
    monkeypatch.setattr(oauth, "exchange_google_code", exchange)
    yield claims
    get_settings.cache_clear()


def begin(client, intent="login", role=None):
    proof = secrets.token_hex(32)
    response = client.post(ROOT + "/start", json={"intent": intent, "role": role, "browser_challenge": hash_token(proof)})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {"configured", "authorization_url"} and payload["configured"]
    params = parse_qs(urlsplit(payload["authorization_url"]).query)
    assert params["code_challenge_method"] == ["S256"]
    assert params["scope"] == ["openid email profile"]
    assert params["redirect_uri"] == ["https://api.example.test/api/v1/auth/google/callback"]
    assert params["nonce"] and params["state"]
    assert "no-store" in response.headers["cache-control"]
    return proof, params["state"][0]


def callback(client, state, error=None):
    params = {"state": state, "error": error} if error else {"state": state, "code": "synthetic-google-code"}
    response = client.get(ROOT + "/callback", params=params, follow_redirects=False)
    assert response.status_code == 303, response.text
    url = urlsplit(response.headers["location"])
    assert (url.netloc, url.path, url.query) == ("fanecto.com", "/auth/callback", "")
    assert "no-store" in response.headers["cache-control"]
    return {k: v[0] for k, v in parse_qs(url.fragment).items()}


def complete(client, proof, handoff, **body):
    response = client.post(ROOT + "/complete", json={"browser_verifier": proof, "handoff": handoff, **body})
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    return response.json()


def test_oauth_signup_preserves_role_verification_and_one_time_flow(client, google):
    assert client.get(ROOT).json()["configured"] is False
    attempt = client.post(ROOT + "/start", json={"intent": "register", "role": "admin", "browser_challenge": hash_token(secrets.token_hex(32))})
    assert attempt.json()["configured"] is False
    proof, state = begin(client, "register", "landlord")
    assert callback(client, "wrong-state") == {"error": "state_mismatch"}
    result = callback(client, state)
    assert set(result) == {"handoff"}
    handoff = result["handoff"]
    assert callback(client, state) == {"error": "state_mismatch"}
    assert complete(client, secrets.token_hex(32), handoff)["status"] == "expired"
    assert complete(client, proof, handoff)["status"] == "profile_required"
    assert complete(client, proof, handoff, phone="bad")["status"] == "invalid_phone"
    signed = complete(client, proof, handoff, phone="+234 800 000 0000")
    assert signed["status"] == "authenticated", signed
    user = signed["user"]
    assert user["role"] == "landlord" and user["verification_status"] == "unverified"
    assert user["email"] == google["email"]
    assert client.get("/api/v1/auth/me", headers=_auth(signed["access_token"])).status_code == 200
    assert complete(client, proof, handoff)["status"] == "expired"
    proof, state = begin(client, "register", "agent")
    again = complete(client, proof, callback(client, state)["handoff"])
    assert again["user"]["id"] == user["id"] and again["user"]["role"] == "landlord"
    _db_exec("UPDATE users SET account_status='banned' WHERE id=?", (user["id"],))
    proof, state = begin(client)
    assert complete(client, proof, callback(client, state)["handoff"])["status"] == "blocked"


def test_oauth_existing_password_account_linking(client, google):
    token, user = _register(client, "student")
    google["email"] = user["email"]
    proof, state = begin(client)
    handoff = callback(client, state)["handoff"]
    assert complete(client, proof, handoff)["status"] == "link_required"
    assert complete(client, proof, handoff, password="bad")["status"] == "invalid_password"
    result = complete(client, proof, handoff, password="secret123")
    assert result["status"] == "authenticated", result
    assert result["user"]["id"] == user["id"]
    proof, state = begin(client)
    assert complete(client, proof, callback(client, state)["handoff"])["user"]["id"] == user["id"]
    google["sub"] = uuid.uuid4().hex
    proof, state = begin(client)
    assert complete(client, proof, callback(client, state)["handoff"])["status"] == "link_unavailable"
    _db_exec("UPDATE users SET role='admin' WHERE id=?", (user["id"],))
    proof, state = begin(client)
    assert complete(client, proof, callback(client, state)["handoff"])["status"] == "admin_password"


def test_oauth_new_login_requires_signup_and_cancel_is_consumed(client, google):
    proof, state = begin(client)
    assert complete(client, proof, callback(client, state)["handoff"])["status"] == "registration_required"
    _, state = begin(client)
    assert callback(client, state, "access_denied") == {"error": "access_denied"}
    assert callback(client, state) == {"error": "state_mismatch"}


def test_oauth_id_token_signature_audience_nonce_expiry():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwks = {"keys": [{**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": "synthetic"}]}
    current = datetime.now(timezone.utc)
    claims = {"iss": "https://accounts.google.com", "aud": "client", "sub": "synthetic-subject", "iat": current,
              "exp": current + timedelta(minutes=5), "nonce": "nonce", "email": "example@gmail.com", "email_verified": True}
    def token(values):
        return jwt.encode(values, key, algorithm="RS256", headers={"kid": "synthetic"})
    assert oauth.checked_claims(token(claims), jwks, "nonce", "client")["email_authoritative"] is True
    assert oauth.checked_claims(token({**claims, "email": "example@example.com"}), jwks, "nonce", "client")["email_authoritative"] is False
    for override in ({"nonce": "wrong"}, {"aud": "other"}, {"iss": "https://example.test"}, {"email_verified": False},
                     {"exp": current - timedelta(minutes=5)}, {"azp": "other"}):
        with pytest.raises(oauth.GoogleOAuthError):
            oauth.checked_claims(token({**claims, **override}), jwks, "nonce", "client")
    with pytest.raises(oauth.GoogleOAuthError):
        oauth.checked_claims(jwt.encode(claims, "fake-key", algorithm="HS256", headers={"kid": "synthetic"}), jwks, "nonce", "client")
