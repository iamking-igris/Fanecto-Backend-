"""Rental chats open before inspection, and only once per renter and listing."""

import uuid


from rent_helpers import offer, decide


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _register(client, role: str) -> tuple[str, str]:
    email = f"{role}-{uuid.uuid4().hex}@example.com"
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "password123",
            "first_name": "Test",
            "last_name": "User",
            "role": role,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return data["access_token"], data["user"]["id"]


def _create(client, token: str) -> dict:
    resp = client.post(
        "/api/v1/properties",
        json={
            "title": "Chat-ready studio",
            "description": "Ask before you inspect",
            "property_type": "studio",
            "state": "Lagos",
            "area": f"Chat{uuid.uuid4().hex[:12]}",
            "address_line": "9 Inquiry Lane",
            "latitude": 6.45,
            "longitude": 3.4,
            "rent_amount": 400_000,
            "rent_frequency": "annually",
            "bedrooms": 1,
            "bathrooms": 1,
        },
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _publish(client, token: str, property_id: str) -> None:
    resp = client.post(
        f"/api/v1/properties/{property_id}/publish", headers=_headers(token)
    )
    assert resp.status_code == 200, resp.text


def test_renter_opens_chat_before_inspection_and_retry_is_idempotent(client):
    landlord_token, landlord_id = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    seeker_token, seeker_id = _register(client, "seeker")
    prop = _create(client, landlord_token)
    pid = prop["id"]
    _publish(client, landlord_token, pid)

    # No inspection and no rent request exist yet.
    opened = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid, "body": "Is the studio still free?"},
        headers=_headers(student_token),
    )
    assert opened.status_code == 200, opened.text
    first = opened.json()
    assert first["context"] == "rental"
    assert first["property_id"] == pid
    assert first["inspection_id"] is None
    assert first["roommate_listing_id"] is None
    assert first["restricted"] is False
    assert first["created_at"]
    assert set(first["participant_ids"]) == {student_id, landlord_id}

    messages = client.get(
        f"/api/v1/messages/conversations/{first['id']}",
        headers=_headers(student_token),
    )
    assert messages.status_code == 200, messages.text
    assert [item["body"] for item in messages.json()] == ["Is the studio still free?"]
    assert messages.json()[0]["sender_id"] == student_id

    again = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid, "body": "Second greeting should not duplicate"},
        headers=_headers(student_token),
    )
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first["id"]
    assert set(again.json()["participant_ids"]) == {student_id, landlord_id}
    messages = client.get(
        f"/api/v1/messages/conversations/{first['id']}",
        headers=_headers(student_token),
    )
    assert [item["body"] for item in messages.json()] == ["Is the studio still free?"]

    reply = client.post(
        f"/api/v1/messages/conversations/{first['id']}",
        json={"body": "Yes, you can move in next month."},
        headers=_headers(landlord_token),
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["sender_id"] == landlord_id

    landlord_threads = client.get(
        "/api/v1/messages/conversations", headers=_headers(landlord_token)
    )
    assert landlord_threads.status_code == 200
    assert first["id"] in {item["id"] for item in landlord_threads.json()}

    # A different renter gets their own thread with the same landlord.
    other = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid},
        headers=_headers(seeker_token),
    )
    assert other.status_code == 200, other.text
    assert other.json()["id"] != first["id"]
    assert other.json()["context"] == "rental"
    assert set(other.json()["participant_ids"]) == {seeker_id, landlord_id}

    stranger_token, _ = _register(client, "student")
    forbidden = client.get(
        f"/api/v1/messages/conversations/{first['id']}",
        headers=_headers(stranger_token),
    )
    assert forbidden.status_code == 403


def test_rental_chat_auth_and_listing_guards(client):
    landlord_token, _ = _register(client, "landlord")
    other_landlord_token, _ = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    prop = _create(client, landlord_token)
    pid = prop["id"]

    missing = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid},
    )
    assert missing.status_code == 401

    draft = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid},
        headers=_headers(student_token),
    )
    assert draft.status_code == 409
    assert "published" in draft.json()["error"]["message"]

    _publish(client, landlord_token, pid)
    owner = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid, "body": "Talking to myself"},
        headers=_headers(landlord_token),
    )
    assert owner.status_code == 403
    assert "own listing" in owner.json()["error"]["message"]

    # Another landlord is a non-owner and may inquire.
    other = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid},
        headers=_headers(other_landlord_token),
    )
    assert other.status_code == 200, other.text
    assert other.json()["context"] == "rental"

    unpublished = client.post(
        f"/api/v1/properties/{pid}/unpublish", headers=_headers(landlord_token)
    )
    assert unpublished.status_code == 200, unpublished.text
    hidden = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid},
        headers=_headers(student_token),
    )
    assert hidden.status_code == 409
    assert "published" in hidden.json()["error"]["message"]

    _publish(client, landlord_token, pid)
    opened = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid},
        headers=_headers(student_token),
    )
    assert opened.status_code == 200, opened.text
    conversation_id = opened.json()["id"]

    request = client.post(
        "/api/v1/payments/rent-requests",
        json={
            "property_id": pid,
            "to_user_id": student_id,
            "annual_rent": 400_000,
            **offer(client, student_token, pid),
        },
        headers=_headers(landlord_token),
    )
    assert request.status_code == 200, request.text
    assert decide(client, student_token, request.json()["id"]).status_code == 200
    paid = client.post(
        f"/api/v1/payments/rent-requests/{request.json()['id']}/pay",
        headers=_headers(student_token),
    )
    assert paid.status_code == 200, paid.text

    # The listing is off the market, so a new chat is rejected, but the
    # thread that was opened before the rent payment still works.
    newcomer_token, _ = _register(client, "student")
    after_rent = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid},
        headers=_headers(newcomer_token),
    )
    assert after_rent.status_code == 409
    still = client.post(
        f"/api/v1/messages/conversations/{conversation_id}",
        json={"body": "I have paid the rent."},
        headers=_headers(student_token),
    )
    assert still.status_code == 200, still.text

    removed = client.delete(
        f"/api/v1/properties/{pid}", headers=_headers(landlord_token)
    )
    # Active rental blocks delete. Relist, then delete, then the chat 404s.
    assert removed.status_code == 409
    relisted = client.post(
        f"/api/v1/properties/{pid}/publish", headers=_headers(landlord_token)
    )
    assert relisted.status_code == 200, relisted.text
    removed = client.delete(
        f"/api/v1/properties/{pid}", headers=_headers(landlord_token)
    )
    assert removed.status_code == 200, removed.text
    gone = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": pid},
        headers=_headers(newcomer_token),
    )
    assert gone.status_code == 404
    unknown = client.post(
        "/api/v1/messages/conversations",
        json={"property_id": str(uuid.uuid4())},
        headers=_headers(student_token),
    )
    assert unknown.status_code == 404
