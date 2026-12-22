from app.integrations.payments import rental_checkout
from test_listing_lifecycle import _register, _headers, _create, _publish
from rent_helpers import offer, decide


def test_management_lifecycle(client, monkeypatch):
    monkeypatch.setattr(rental_checkout, "mode", lambda: "mock")
    landlord, owner_id = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    outsider, _ = _register(client, "landlord")
    student, student_id = _register(client, "student")
    prop = _create(client, landlord)
    pid = prop["id"]
    _publish(client, landlord, pid)
    base = "/api/v1/agreements"
    directory = client.get("/api/v1/profiles/agents", headers=_headers(landlord))
    card = next(x for x in directory.json() if x["id"] == agent_id)
    assert card["eligible"] and not card["identity_verified"]
    assert "email" not in card
    chat = client.post(f"{base}/chat/{agent_id}", headers=_headers(landlord)).json()
    assert client.post(f"{base}/chat/{agent_id}", headers=_headers(landlord)).json() == chat
    body = {"property_id": pid, "agent_id": agent_id, "commission": 10, "responsibilities": "Manage enquiries"}
    assert client.post(base, json=body, headers=_headers(outsider)).status_code == 404
    created = client.post(base, json=body, headers=_headers(landlord))
    assert created.status_code == 201, created.text
    a = created.json()
    url = base + "/" + a["id"] + "/decision"
    def respond(token, action, version, **kw):
        return client.post(url, headers=_headers(token), json=dict(action=action, version=version, **kw))
    assert respond(landlord, "accept", 1).status_code == 409
    assert respond(outsider, "accept", 1).status_code == 403
    assert client.post(base, json=body, headers=_headers(landlord)).status_code == 409
    counter = respond(agent, "counter", 1, terms={"commission": 15, "responsibilities": "Manage enquiries and viewings"})
    assert counter.status_code == 200, counter.text
    assert respond(landlord, "accept", 1).status_code == 409
    accepted = respond(landlord, "accept", 2)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "active"
    mine = client.get("/api/v1/properties?mine=true", headers=_headers(agent)).json()
    assert any(x["id"] == pid and x["agent_user_id"] == agent_id for x in mine)
    assert client.delete(f"/api/v1/properties/{pid}", headers=_headers(agent)).status_code == 403
    rental = offer(client, student, pid)
    new = client.post("/api/v1/payments/rent-requests", headers=_headers(agent),
                      json={**rental,"property_id":pid,"to_user_id":student_id,"annual_rent":100000})
    assert new.status_code == 200, new.text
    req = new.json()
    assert req["total_payable"] == 105000 and req["net_rent"] == 15000
    assert decide(client, student, req["id"]).status_code == 200
    paid = client.post(f"/api/v1/payments/rent-requests/{req['id']}/pay", headers=_headers(student))
    assert paid.status_code == 200, paid.text
    assert respond(landlord,"end",3).status_code == 200
    mine = client.get("/api/v1/properties?mine=true", headers=_headers(agent)).json()
    assert all(x["id"] != pid for x in mine)
    assert client.patch(f"/api/v1/properties/{pid}", json={"title":"Changed"}, headers=_headers(agent)).status_code == 403
    for token, net in ((landlord,85000),(agent,15000)):
        rows = client.get("/api/v1/payments/rent-requests", headers=_headers(token)).json()
        recorded = next(x for x in rows if x["id"] == req["id"])
        assert recorded["net_rent"] == net and recorded["status"] == "paid"
