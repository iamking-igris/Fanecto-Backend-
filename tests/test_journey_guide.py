"""Mandatory journey guide: persistent sequential progress, role rules and isolation."""
import uuid

import pytest

PATH = "/api/v1/auth/me/journey-guide"


def register(client, role):
    email = f"guide-{uuid.uuid4().hex}@test.fanecto"
    r = client.post("/api/v1/auth/register", json={"email": email, "password": "secret123", "role": role, "first_name": "Guide", "last_name": "Tester"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}, email


@pytest.mark.parametrize("role,count", [("student", 8), ("seeker", 8), ("landlord", 6), ("agent", 10)])
def test_complete_only_in_order_and_persist_on_relogin(client, role, count):
    headers, email = register(client, role)
    initial = client.get(PATH, headers=headers).json()
    assert (initial["required"], initial["completed"], initial["total_steps"], initial["completed_steps"]) == (True, False, count, 0)
    version = initial["version"]
    assert client.post(PATH, json={"version": version, "step": count, "acknowledge": True}, headers=headers).status_code == 409
    assert client.post(PATH, json={"version": version+1, "step": 1}, headers=headers).status_code == 409
    assert client.post(PATH, json={"version": version, "step": 1, "acknowledge": True}, headers=headers).status_code == 422
    for step in range(1, count+1):
        payload = {"version": version, "step": step, "acknowledge": step == count}
        if step == count:
            assert client.post(PATH, json={**payload, "acknowledge": False}, headers=headers).status_code == 422
        response = client.post(PATH, json=payload, headers=headers)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["completed_steps"] == step
        assert result["completed"] == (step == count)
        assert client.post(PATH, json=payload, headers=headers).json() == result
    login = client.post("/api/v1/auth/login", json={"email": email, "password": "secret123"})
    assert login.status_code == 200
    fresh = {"Authorization": "Bearer " + login.json()["access_token"]}
    assert client.get(PATH, headers=fresh).json() == result
    assert result["completed_at"] is not None


def test_exempt_inspector_and_account_isolation(client):
    inspector, _ = register(client, "inspector")
    status = client.get(PATH, headers=inspector).json()
    assert not status["required"] and status["completed"]
    assert client.post(PATH, json={"version": 1, "step": 1}, headers=inspector).status_code == 403
    first, _ = register(client, "student")
    second, _ = register(client, "student")
    assert client.post(PATH, json={"version": 1, "step": 1}, headers=first).status_code == 200
    assert client.get(PATH, headers=second).json()["completed_steps"] == 0
    assert client.get(PATH).status_code == 401
    # Generic profile edits cannot grant completion.
    client.patch("/api/v1/auth/me", json={"completed_steps": 8, "completed_at": "2026-01-01T00:00:00Z"}, headers=second)
    assert client.get(PATH, headers=second).json()["completed_steps"] == 0
