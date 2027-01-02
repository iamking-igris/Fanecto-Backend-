"""Proposal-options edge cases that unblock the landlord Send proposal modal."""

from test_listing_lifecycle import _create, _headers, _register as _legacy_register
from test_manual_trust import admin, upload, submit, decision


def _approve(client, headers, kind, **kwargs):
    response = submit(client, headers, {kind: upload(client, headers)}, **kwargs)
    assert response.status_code == 200, response.text
    result = decision(client, admin(client), response.json())
    assert result.status_code == 200, result.text


def _register(client, role):
    token, uid = _legacy_register(client, role)
    _approve(client, _headers(token), "nin_evidence", **({"business_registered": False} if role == "agent" else {}))
    return token, uid


def _publish(client, token, pid):
    _approve(client, _headers(token), "ownership_evidence", property_id=pid)
    response = client.post(f"/api/v1/properties/{pid}/publish", headers=_headers(token))
    assert response.status_code == 200, response.text



def test_proposal_options_without_preselected_ids_can_propose(client):
    landlord, _ = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    prop = _create(client, landlord, title="Kush apartment")
    _publish(client, landlord, prop["id"])

    options = client.get("/api/v1/agreements/proposal-options", headers=_headers(landlord))
    assert options.status_code == 200, options.text
    payload = options.json()
    assert payload["property_id"] is None
    assert payload["agent_id"] is None
    assert payload["can_propose"] is True
    assert any(row["id"] == prop["id"] and row["can_propose_agreement"] for row in payload["properties"])
    assert any(row["id"] == agent_id and row["eligible"] for row in payload["agents"])


def test_proposal_options_after_selecting_listing_and_agent(client):
    landlord, _ = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    prop = _create(client, landlord, title="Kush apartment")
    pid = prop["id"]
    _publish(client, landlord, pid)

    opened = client.get("/api/v1/agreements/proposal-options", headers=_headers(landlord))
    assert opened.json()["can_propose"] is True

    selected = client.get(
        "/api/v1/agreements/proposal-options",
        params={"property_id": pid, "agent_id": agent_id},
        headers=_headers(landlord),
    )
    assert selected.status_code == 200, selected.text
    payload = selected.json()
    assert payload["can_propose"] is True
    assert payload["property"]["id"] == pid
    assert payload["agent"]["id"] == agent_id
    assert payload["agent"]["eligible"] is True


def test_custom_commission_proposal_is_accepted(client):
    landlord, _ = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    prop = _create(client, landlord, title="Kush apartment")
    pid = prop["id"]
    _publish(client, landlord, pid)

    created = client.post(
        "/api/v1/agreements",
        json={
            "property_id": pid,
            "agent_id": agent_id,
            "commission": 5,
            "responsibilities": "Manage tenant enquiries, viewings, and listing updates.",
        },
        headers=_headers(landlord),
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["commission"] == 5
    assert body["status"] == "pending"
    assert body["can_end"] is True


def test_rejected_or_ended_listing_can_be_proposed_again(client):
    landlord, _ = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    prop = _create(client, landlord, title="Reusable listing")
    pid = prop["id"]
    _publish(client, landlord, pid)

    first = client.post(
        "/api/v1/agreements",
        json={"property_id": pid, "agent_id": agent_id, "commission": 8, "responsibilities": "First try"},
        headers=_headers(landlord),
    )
    assert first.status_code == 201, first.text
    rejected = client.post(
        f"/api/v1/agreements/{first.json()['id']}/decision",
        json={"action": "reject", "version": 1},
        headers=_headers(agent),
    )
    assert rejected.status_code == 200, rejected.text

    options = client.get(
        "/api/v1/agreements/proposal-options",
        params={"property_id": pid, "agent_id": agent_id},
        headers=_headers(landlord),
    )
    assert options.status_code == 200, options.text
    assert options.json()["can_propose"] is True
    assert options.json()["property"]["can_propose_agreement"] is True

    second = client.post(
        "/api/v1/agreements",
        json={"property_id": pid, "agent_id": agent_id, "commission": 5, "responsibilities": "Second try"},
        headers=_headers(landlord),
    )
    assert second.status_code == 201, second.text
    accepted = client.post(
        f"/api/v1/agreements/{second.json()['id']}/decision",
        json={"action": "accept", "version": 1},
        headers=_headers(agent),
    )
    assert accepted.status_code == 200, accepted.text
    assert client.get(f"/api/v1/properties/{pid}").status_code == 200
    assert next(p for p in client.get("/api/v1/properties/mine", headers=_headers(agent)).json() if p["id"] == pid)["owner_authority_approved"] is True
    ended = client.post(
        f"/api/v1/agreements/{second.json()['id']}/decision",
        json={"action": "end", "version": 2},
        headers=_headers(landlord),
    )
    assert ended.status_code == 200, ended.text
    assert ended.json()["status"] == "ended"
    assert ended.json()["can_end"] is False

    again = client.get(
        "/api/v1/agreements/proposal-options",
        params={"property_id": pid},
        headers=_headers(landlord),
    )
    assert again.status_code == 200, again.text
    assert again.json()["can_propose"] is True
    third = client.post(
        "/api/v1/agreements",
        json={"property_id": pid, "agent_id": agent_id, "commission": 12, "responsibilities": "After ending"},
        headers=_headers(landlord),
    )
    assert third.status_code == 201, third.text


def test_proposal_options_with_only_agent_or_listing(client):
    landlord, _ = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    prop = _create(client, landlord, title="Partial prefill listing")
    pid = prop["id"]

    listing_only = client.get(
        "/api/v1/agreements/proposal-options",
        params={"property_id": pid},
        headers=_headers(landlord),
    )
    assert listing_only.status_code == 200, listing_only.text
    assert listing_only.json()["can_propose"] is True

    agent_only = client.get(
        "/api/v1/agreements/proposal-options",
        params={"agent_id": agent_id},
        headers=_headers(landlord),
    )
    assert agent_only.status_code == 200, agent_only.text
    assert agent_only.json()["can_propose"] is True


def test_handover_waits_for_landlord_property_authority(client):
    landlord, _ = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    pid = _create(client, landlord, title="Awaiting authority")["id"]
    proposal = client.post("/api/v1/agreements", json={"property_id": pid, "agent_id": agent_id}, headers=_headers(landlord))
    assert proposal.status_code == 201, proposal.text
    aid = proposal.json()["id"]
    url = f"/api/v1/agreements/{aid}/decision"
    assert client.post(url, json={"action": "accept", "version": 1}, headers=_headers(agent)).status_code == 403
    _publish(client, landlord, pid)
    accepted = client.post(url, json={"action": "accept", "version": 1}, headers=_headers(agent))
    assert accepted.status_code == 200, accepted.text
    assert client.get(f"/api/v1/properties/{pid}").status_code == 200
