"""Shared registration switch: real API, synthetic accounts and OAuth claims."""
import secrets
import uuid

from app.core.security import hash_token
from app.services.platform_settings import defaults, merge_defaults
from test_frontend_contract import _auth, _db_exec, _register
from test_google_oauth import ROOT as GOOGLE, begin, callback, complete, google  # noqa: F401


def signup(client, role="seeker"):
    return client.post("/api/v1/auth/register", json={
        "email": f"{uuid.uuid4().hex}@test.fanecto", "password": "secret123",
        "first_name": "Rollout", "last_name": "Tester", "role": role,
    })


def admin_headers(client):
    _, user = _register(client, "student")
    _db_exec("UPDATE users SET role='admin' WHERE id=?", (user["id"],))
    logged = client.post("/api/v1/auth/login", json={"email": user["email"], "password": "secret123"})
    assert logged.status_code == 200, logged.text
    return _auth(logged.json()["access_token"])


def toggle(client, headers, enabled):
    return client.patch("/api/v1/admin/settings", headers=headers, json={
        "reason": "Registration rollout test", "platform": {"seeker_signups_enabled": enabled},
    })


def test_defaults_and_old_settings_are_hidden():
    assert defaults()["platform"]["seeker_signups_enabled"] is False
    assert merge_defaults({"platform": {"signups_enabled": True}})["platform"]["seeker_signups_enabled"] is False


def test_admin_switch_persists_and_only_blocks_new_seekers(rollout_client):
    client = rollout_client
    headers = admin_headers(client)
    config = client.get("/api/v1/platform/config")
    assert config.json()["seeker_signups_enabled"] is False
    assert "no-store" in config.headers["cache-control"]
    assert signup(client).status_code == 403
    response = signup(client, "student")
    assert response.status_code == 200
    assert toggle(client, _auth(response.json()["access_token"]), True).status_code == 403
    assert toggle(client, headers, "yes").status_code == 422
    updated = toggle(client, headers, True)
    assert updated.status_code == 200, updated.text
    assert updated.json()["settings"]["platform"]["seeker_signups_enabled"] is True
    assert client.get("/api/v1/platform/config").json()["seeker_signups_enabled"] is True
    created = signup(client)
    assert created.status_code == 200, created.text
    user = created.json()["user"]
    assert toggle(client, headers, False).status_code == 200
    assert signup(client).status_code == 403
    assert client.get("/api/v1/auth/me", headers=_auth(created.json()["access_token"])).status_code == 200
    assert client.post("/api/v1/auth/login", json={"email": user["email"], "password": "secret123"}).status_code == 200
    history = client.get("/api/v1/admin/settings/history", headers=headers).json()
    assert any(change["key"] == "platform.seeker_signups_enabled" for entry in history for change in entry["changes"])


def test_google_registration_rechecks_role_at_completion(rollout_client, google):
    client = rollout_client
    headers = admin_headers(client)
    assert toggle(client, headers, False).status_code == 200
    blocked = client.post(GOOGLE + "/start", json={
        "intent": "register", "role": "seeker", "browser_challenge": hash_token(secrets.token_hex(32)),
    })
    assert blocked.status_code == 200
    assert blocked.json()["configured"] is False
    assert toggle(client, headers, True).status_code == 200
    proof, state = begin(client, "register", "seeker")
    handoff = callback(client, state)["handoff"]
    assert toggle(client, headers, False).status_code == 200
    assert complete(client, proof, handoff, phone="+234 800 000 0000")["status"] == "role_signups_closed"
    assert toggle(client, headers, True).status_code == 200
    proof, state = begin(client, "register", "seeker")
    result = complete(client, proof, callback(client, state)["handoff"], phone="+234 800 000 0000")
    assert result["status"] == "authenticated", result
    assert result["user"]["role"] == "seeker"
    assert toggle(client, headers, False).status_code == 200
    proof, state = begin(client)
    assert complete(client, proof, callback(client, state)["handoff"])["status"] == "authenticated"
