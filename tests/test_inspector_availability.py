from test_inspection_api import _register, _auth, _published_property, _full_chain

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def config(status="open"):
    week = {d: {"mode": "unconfigured", "slots": []} for d in DAYS}
    week["mon"] = {"mode": "available", "slots": [{"id": "a", "start": "09:00", "end": "12:00"}]}
    return {"status": status, "week": week, "service_areas": [" Yaba ", "yaba", "Akoka"]}


def test_availability_roundtrip_and_directory(client):
    token, inspector = _register(client, "inspector")
    student_token, _ = _register(client, "student")
    headers = _auth(token)
    path = "/api/v1/inspections/availability"
    assert client.put(path, json=config(), headers=_auth(student_token)).status_code == 403
    initial = client.get("/api/v1/auth/me", headers=headers).json()["inspector_availability"]
    assert initial["status"] == "not_configured"
    assert initial["week"]["mon"]["slots"] == []
    bad = config()
    bad["week"]["mon"]["slots"].append({"id": "b", "start": "11:00", "end": "13:00"})
    assert client.put(path, json=bad, headers=headers).status_code == 422
    bad = config()
    bad["service_areas"] = []
    assert client.put(path, json=bad, headers=headers).status_code == 422
    reply = client.put(path, json=config(), headers=headers)
    assert reply.status_code == 200, reply.text
    stored = reply.json()["inspector_availability"]
    assert stored["service_areas"] == ["Yaba", "Akoka"]
    assert stored["updated_at"]
    assert client.get("/api/v1/auth/me", headers=headers).json()["inspector_availability"] == stored
    directory = client.get("/api/v1/profiles/inspectors", headers=_auth(student_token))
    assert directory.status_code == 200, directory.text
    row = next(r for r in directory.json() if r["id"] == inspector["id"])
    assert row["service_areas"] == ["Yaba", "Akoka"]
    assert "email" not in row and "phone" not in row
    landlord_token, _ = _register(client, "landlord")
    prop = _published_property(client, landlord_token)
    request = {"property_id": prop, "inspector_id": inspector["id"]}
    existing = client.post("/api/v1/inspections/requests", json=request, headers=_auth(student_token))
    assert existing.status_code == 200, existing.text
    paused = config("paused")
    assert client.put(path, json=paused, headers=headers).status_code == 200
    assert client.post("/api/v1/inspections/requests", json=request, headers=_auth(student_token)).json()["id"] == existing.json()["id"]
    second_token, _ = _register(client, "student")
    assert client.post("/api/v1/inspections/requests", json=request, headers=_auth(second_token)).status_code == 409
    assert inspector["id"] not in [r["id"] for r in client.get("/api/v1/profiles/inspectors", headers=_auth(student_token)).json()]
    paused["service_areas"] = []
    assert client.put(path, json=paused, headers=headers).json()["inspector_availability"]["service_areas"] == []


def test_start_and_report_require_payment_and_authorization(client):
    ctx = _full_chain(client)
    job = "/api/v1/inspections/" + ctx["inspection_id"]
    inspector = _auth(ctx["inspector_token"])
    student = _auth(ctx["seeker_token"])
    assert client.post(job + "/start", headers=student).status_code == 403
    assert client.post(job + "/start", headers=inspector).status_code == 409
    assert client.post(job + "/report", headers=inspector, json={"body": {"notes": "Not paid"}}).status_code == 409
    quote = "/api/v1/inspections/quotes/" + ctx["quote"]["id"]
    assert client.post(quote + "/respond", headers=student, json={"action": "accept"}).status_code == 200
    assert client.post(quote + "/pay", headers=student).status_code == 200
    assert client.post(job + "/start", headers=inspector).status_code == 409
    assert client.post(job + "/access", headers=_auth(ctx["landlord_token"]), json={"decision": "approve"}).status_code == 200
    assert client.post(job + "/start", headers=inspector).json()["status"] == "in_progress"
    assert client.post(job + "/start", headers=inspector).json()["status"] == "in_progress"
    assert client.post(job + "/report", headers=inspector, json={"body": {"notes": "Visited"}}).status_code == 200
    assert client.post(job + "/report", headers=inspector, json={"body": {"notes": "Duplicate"}}).status_code == 409


def test_inspector_declines_unquoted_request(client):
    student, _ = _register(client, "student")
    inspector, person = _register(client, "inspector")
    landlord, _ = _register(client, "landlord")
    property_id = _published_property(client, landlord)
    response = client.post("/api/v1/inspections/requests", headers=_auth(student),
                           json={"property_id": property_id, "inspector_id": person["id"]})
    url = "/api/v1/inspections/" + response.json()["id"] + "/decline"
    assert client.post(url, headers=_auth(student)).status_code == 403
    assert client.post(url, headers=_auth(inspector)).json()["status"] == "declined"
    assert client.post(url, headers=_auth(inspector)).json()["status"] == "declined"
