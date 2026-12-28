from test_frontend_contract import _register, _auth, _db_exec
from app.api.v1.endpoints.admin import RESOURCES


def test_console(client, monkeypatch):
    monkeypatch.setenv("EMAIL_PROVIDER", "")
    root = "/api/v1/admin/"
    token, actor = _register(client, "seeker")
    owner, target = _register(client, "landlord")
    headers = _auth(token)
    path = root + "operations/people/" + target["id"]
    award = {"action": "award", "reason": "Consistent service"}
    assert client.post(path, json=award, headers=headers).status_code == 403
    _db_exec("UPDATE users SET role='admin' WHERE id=?", (actor["id"],))
    for kind in RESOURCES:
        url = root + "operations/" + kind
        assert client.get(url, headers=_auth(owner)).status_code == 403
        r = client.get(url, headers=headers, params={"q": "Ada"})
        assert r.status_code == 200, r.text
    assert client.post(path, json=dict(award,reason=" "), headers=headers).status_code == 422
    assert client.post(path, json=award, headers=headers).status_code == 200
    assert client.post(path, json=award, headers=headers).status_code == 409
    person = client.get(root+"operations/people", params={"q":target["id"]}, headers=headers).json()["items"][0]
    assert person["fields"]["fanecto_verified"] and "email" not in person["fields"]
    assert client.post(path, json=dict(award,action="revoke"), headers=headers).status_code == 200
    assert client.get(root+"operations/audit", params={"q":target["id"]},headers=headers).json()["total"] >= 2
    for key in ("identity","database","email","storage","payments"):
        url = root+"diagnostics/"+key
        assert client.post(url,headers=_auth(owner)).status_code == 403
        assert client.post(url,headers=headers).status_code == 200
        assert client.post(url,headers=headers).status_code == 429


def test_support_and_mail(client, monkeypatch):
    import httpx
    for key in list(__import__("os").environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key)
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "session_secret", "test-diagnostic-secret-32-characters")
    token, actor = _register(client, "seeker")
    headers = _auth(token)
    ticket = client.post("/api/v1/support/tickets", headers=headers,
                         json={"category": "general", "subject": "Need help", "description": "Test ticket"})
    path = "/api/v1/admin/operations/support/" + ticket.json()["id"]
    _db_exec("UPDATE users SET role='admin', email_verified_at=NULL WHERE id=?", (actor["id"],))
    for action in ["review", "resolve", "reopen"]:
        assert client.post(path, headers=headers, json={"action":action,"reason":"Test decision"}).status_code == 200

    async def capture(self, url, **kwargs):
        assert url == "https://api.resend.com/emails"
        assert kwargs["json"]["to"] == [actor["email"]]
        assert "/brand/icon.jpg" in kwargs["json"]["html"]
        assert "FANECTO" in kwargs["json"]["html"]
        return httpx.Response(202)

    monkeypatch.setattr(httpx.AsyncClient, "post", capture)
    monkeypatch.setattr(get_settings(), "email_enabled", True)
    monkeypatch.setattr(get_settings(), "email_provider", "resend")
    monkeypatch.setattr(get_settings(), "email_api_key", "test-only")
    result = client.post("/api/v1/admin/diagnostics/email", headers=headers, json={"to":"other@example.com"})
    assert "Accepted by Resend" in result.json()["result"]


def test_user_management_and_announcement(client):
    root = "/api/v1/admin/"
    token, actor = _register(client, "seeker")
    other, target = _register(client, "agent")
    headers = _auth(token)
    _db_exec("UPDATE users SET role='admin' WHERE id=?", (actor["id"],))
    response = client.get(root+"operations/users", headers=headers, params={"q": target["email"]})
    assert response.status_code == 200, response.text
    row = response.json()["items"][0]
    assert row["id"] == target["id"]
    path = root+"operations/users/"+target["id"]
    assert client.post(path, headers=headers, json={"action":"suspend","reason":"Review"}).status_code == 200
    assert client.get(root+"operations/suspended", headers=headers, params={"q":target["id"]}).json()["total"] == 1
    assert client.post(path, headers=headers, json={"action":"restore access","reason":"Cleared"}).status_code == 200
    assert client.post(root+"operations/users/"+actor["id"], headers=headers, json={"action":"suspend","reason":"Review"}).status_code == 409
    assert client.get(root+"metrics", headers=headers).status_code == 200
    assert client.get(root+"configuration", headers=headers).status_code == 200
    body = {"title":"Test notice","message":"Test only","audience":"agent","confirmed":True}
    assert client.post(root+"announcements", headers=_auth(other), json=body).status_code == 403
    assert client.post(root+"announcements", headers=headers, json=body).status_code == 200
    assert client.get(root+"operations/announcements", headers=headers).json()["total"] >= 1
