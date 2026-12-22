"""Agent inventory, managed listings, inquiry routing, leads, and proposals."""

from test_listing_lifecycle import _create, _headers, _publish, _register


def _mine(client, token):
    resp = client.get("/api/v1/properties?mine=true", headers=_headers(token))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _activate_management(client, landlord, agent, agent_id, property_id):
    created = client.post(
        "/api/v1/agreements",
        json={
            "property_id": property_id,
            "agent_id": agent_id,
            "commission": 10,
            "responsibilities": "Manage enquiries",
        },
        headers=_headers(landlord),
    )
    assert created.status_code == 201, created.text
    accepted = client.post(
        f"/api/v1/agreements/{created.json()['id']}/decision",
        json={"action": "accept", "version": 1},
        headers=_headers(agent),
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "active"
    return accepted.json()


def test_agent_posted_listing_stays_in_agent_inventory(client):
    agent, agent_id = _register(client, "agent")
    listing = _create(client, agent, title="Agent owned studio")
    pid = listing["id"]
    assert listing["owner_user_id"] == agent_id
    assert listing["agent_user_id"] == agent_id
    assert listing["listing_kind"] == "owned"
    assert listing["inquiry_recipient"] == "agent"

    draft_ids = {row["id"] for row in _mine(client, agent)}
    assert pid in draft_ids
    alias = client.get("/api/v1/properties/mine", headers=_headers(agent))
    assert alias.status_code == 200, alias.text
    assert pid in {row["id"] for row in alias.json()}

    published = _publish(client, agent, pid)
    assert published["status"] == "published"
    after = next(row for row in _mine(client, agent) if row["id"] == pid)
    assert after["status"] == "published"
    assert after["agent_user_id"] == agent_id
    detail = client.get(f"/api/v1/properties/{pid}", headers=_headers(agent))
    assert detail.status_code == 200, detail.text
    patched = client.patch(
        f"/api/v1/properties/{pid}",
        json={"title": "Agent owned studio updated"},
        headers=_headers(agent),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["title"] == "Agent owned studio updated"
    assert pid in {row["id"] for row in _mine(client, agent)}


def test_managed_property_appears_with_metadata_and_public_agent_card(client):
    landlord, landlord_id = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    outsider, _ = _register(client, "agent")
    prop = _create(client, landlord, title="Landlord duplex")
    pid = prop["id"]
    _publish(client, landlord, pid)
    agreement = _activate_management(client, landlord, agent, agent_id, pid)

    mine = next(row for row in _mine(client, agent) if row["id"] == pid)
    assert mine["listing_kind"] == "managed"
    assert mine["agent_managed"] is True
    assert mine["agent_user_id"] == agent_id
    assert mine["owner_user_id"] == landlord_id
    assert mine["management"]["id"] == agreement["id"]
    assert mine["management"]["status"] == "active"
    assert mine["management"]["commission"] == 10
    assert mine["landlord"]["id"] == landlord_id
    assert mine["managing_agent"]["id"] == agent_id

    public = client.get(f"/api/v1/properties/{pid}")
    assert public.status_code == 200, public.text
    body = public.json()
    assert body["agent_managed"] is True
    assert body["inquiry_recipient"] == "agent"
    assert body["inquiry_user_id"] == agent_id
    assert body["managing_agent"]["id"] == agent_id
    assert body["managing_agent"]["display_name"]
    assert "identity_verified" in body["managing_agent"]
    listed = client.get("/api/v1/properties", params={"area": prop["area"]})
    card = next(row for row in listed.json() if row["id"] == pid)
    assert card["agent_managed"] is True
    assert card["managing_agent"]["id"] == agent_id

    viewed = client.get(f"/api/v1/properties/{pid}", headers=_headers(agent))
    assert viewed.status_code == 200
    edited = client.patch(
        f"/api/v1/properties/{pid}",
        json={"description": "Managed by the assigned agent"},
        headers=_headers(agent),
    )
    assert edited.status_code == 200, edited.text
    assert client.delete(f"/api/v1/properties/{pid}", headers=_headers(agent)).status_code == 403
    assert client.patch(
        f"/api/v1/properties/{pid}",
        json={"title": "Hijacked"},
        headers=_headers(outsider),
    ).status_code == 403
    landlord_view = next(row for row in _mine(client, landlord) if row["id"] == pid)
    assert landlord_view["owner_user_id"] == landlord_id
    assert landlord_view["can_propose_agreement"] is False


def test_inquiry_on_managed_listing_routes_to_agent(client):
    landlord, landlord_id = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    student, student_id = _register(client, "student")
    unmanaged = _create(client, landlord, title="Landlord still manages this")
    _publish(client, landlord, unmanaged["id"])
    managed = _create(client, landlord, title="Agent answers this one")
    pid = managed["id"]
    _publish(client, landlord, pid)
    _activate_management(client, landlord, agent, agent_id, pid)

    landlord_chat = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": unmanaged["id"], "body": "Is this still free?"},
        headers=_headers(student),
    )
    assert landlord_chat.status_code == 200, landlord_chat.text
    assert set(landlord_chat.json()["participant_ids"]) == {student_id, landlord_id}

    opened = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid, "body": "Can I view this Saturday?"},
        headers=_headers(student),
    )
    assert opened.status_code == 200, opened.text
    conv = opened.json()
    assert conv["context"] == "rental"
    assert conv["property_id"] == pid
    assert set(conv["participant_ids"]) == {student_id, agent_id}
    assert landlord_id not in conv["participant_ids"]

    agent_threads = client.get("/api/v1/messages/conversations", headers=_headers(agent))
    assert conv["id"] in {row["id"] for row in agent_threads.json()}
    history = client.get(
        f"/api/v1/messages/conversations/{conv['id']}",
        headers=_headers(agent),
    )
    assert history.status_code == 200, history.text
    assert history.json()[0]["body"] == "Can I view this Saturday?"
    reply = client.post(
        f"/api/v1/messages/conversations/{conv['id']}",
        json={"body": "Yes, Saturday morning works."},
        headers=_headers(agent),
    )
    assert reply.status_code == 200, reply.text
    landlord_history = client.get(
        f"/api/v1/messages/conversations/{conv['id']}",
        headers=_headers(landlord),
    )
    assert landlord_history.status_code == 403


def test_agent_leads_discover_landlords_and_open_pitch_chat(client):
    landlord, landlord_id = _register(client, "landlord")
    agent, _ = _register(client, "agent")
    student, _ = _register(client, "student")
    unmanaged = _create(client, landlord, title="Needs a manager")
    managed = _create(client, landlord, title="Already assigned")
    _publish(client, landlord, unmanaged["id"])
    _publish(client, landlord, managed["id"])
    other_agent, other_agent_id = _register(client, "agent")
    _activate_management(client, landlord, other_agent, other_agent_id, managed["id"])

    denied = client.get("/api/v1/leads/landlords", headers=_headers(student))
    assert denied.status_code == 403
    leads = client.get("/api/v1/leads/landlords", headers=_headers(agent))
    assert leads.status_code == 200, leads.text
    card = next(row for row in leads.json() if row["id"] == landlord_id)
    assert card["unmanaged_property_count"] >= 1
    assert unmanaged["id"] in {row["id"] for row in card["properties"]}
    assert managed["id"] not in {row["id"] for row in card["properties"]}
    assert "email" not in card

    detail = client.get(f"/api/v1/leads/landlords/{landlord_id}", headers=_headers(agent))
    assert detail.status_code == 200, detail.text
    assert unmanaged["id"] in {row["id"] for row in detail.json()["properties"]}

    chat = client.post(
        f"/api/v1/leads/landlords/{landlord_id}/chat",
        headers=_headers(agent),
    )
    assert chat.status_code == 200, chat.text
    conversation_id = chat.json()["conversation_id"]
    again = client.post(
        f"/api/v1/agreements/chat/{landlord_id}",
        headers=_headers(agent),
    )
    assert again.status_code == 200, again.text
    assert again.json()["id"] == conversation_id
    pitched = client.post(
        f"/api/v1/messages/conversations/{conversation_id}",
        json={"body": "I can manage this listing and handle tenant enquiries."},
        headers=_headers(agent),
    )
    assert pitched.status_code == 200, pitched.text
    landlord_inbox = client.get("/api/v1/messages/conversations", headers=_headers(landlord))
    assert conversation_id in {row["id"] for row in landlord_inbox.json()}


def test_landlord_can_propose_from_property_agent_or_chat_context(client):
    landlord, landlord_id = _register(client, "landlord")
    agent, agent_id = _register(client, "agent")
    prop = _create(client, landlord, title="Quick propose listing")
    pid = prop["id"]
    mine = next(row for row in _mine(client, landlord) if row["id"] == pid)
    assert mine["can_propose_agreement"] is True
    assert mine["agent_managed"] is False

    defaults = client.get("/api/v1/agreements/defaults", headers=_headers(landlord))
    assert defaults.status_code == 200, defaults.text
    assert defaults.json()["commission"] == 10
    assert defaults.json()["responsibilities"]

    chat = client.post(f"/api/v1/agreements/chat/{agent_id}", headers=_headers(landlord))
    assert chat.status_code == 200, chat.text
    options = client.get(
        "/api/v1/agreements/proposal-options",
        params={"property_id": pid, "agent_id": agent_id, "conversation_id": chat.json()["id"]},
        headers=_headers(landlord),
    )
    assert options.status_code == 200, options.text
    payload = options.json()
    assert payload["can_propose"] is True
    assert payload["property"]["id"] == pid
    assert payload["agent"]["id"] == agent_id
    assert any(row["id"] == pid and row["can_propose_agreement"] for row in payload["properties"])
    assert any(row["id"] == agent_id for row in payload["agents"])

    created = client.post(
        "/api/v1/agreements",
        json={
            "property_id": pid,
            "agent_id": agent_id,
            "conversation_id": chat.json()["id"],
        },
        headers=_headers(landlord),
    )
    assert created.status_code == 201, created.text
    agreement = created.json()
    assert agreement["commission"] == 10
    assert agreement["responsibilities"]
    assert agreement["property_id"] == pid
    assert agreement["agent_id"] == agent_id
    fetched = client.get(f"/api/v1/agreements/{agreement['id']}", headers=_headers(landlord))
    assert fetched.status_code == 200, fetched.text
    blocked = client.get(
        "/api/v1/agreements/proposal-options",
        params={"property_id": pid, "agent_id": agent_id},
        headers=_headers(landlord),
    )
    assert blocked.status_code == 200
    assert blocked.json()["can_propose"] is False
    after = next(row for row in _mine(client, landlord) if row["id"] == pid)
    assert after["can_propose_agreement"] is False
    assert after["management"]["status"] == "pending"
    assert landlord_id == agreement["landlord_id"]
