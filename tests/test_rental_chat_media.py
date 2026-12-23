"""Rental chat receipt and private attachment integration regression tests."""
from urllib.parse import urlparse

from test_properties_api import _register, _headers, _create_property


def test_rental_chat_read_receipt_and_private_media(client, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "chat_media_screening_enabled", False)
    def unavailable(*args):
        raise AssertionError("Media extraction must not run while paused")
    monkeypatch.setattr("app.services.rental_media.extract", unavailable)
    landlord, landlord_id = _register(client, "landlord")
    student, student_id = _register(client, "student")
    stranger, _ = _register(client, "student")
    prop = _create_property(client, landlord)
    publish = client.post(f"/api/v1/properties/{prop['id']}/publish", headers=_headers(landlord))
    assert publish.status_code == 200, publish.text
    response = client.post("/api/v1/messages/conversations", headers=_headers(student), json={"property_id": prop["id"]})
    assert response.status_code == 200, response.text
    thread = response.json()["id"]
    endpoint = f"/api/v1/messages/conversations/{thread}"

    sent = client.post(endpoint, headers=_headers(student), json={"body": "Is this still available?"})
    assert sent.status_code == 200, sent.text
    message = sent.json()
    read = client.post(endpoint + "/read", headers=_headers(landlord), json={"through_message_id": message["id"]})
    assert read.status_code == 200, read.text
    rows = client.get("/api/v1/messages/conversations", headers=_headers(student)).json()
    row = next(row for row in rows if row["id"] == thread)
    assert row["peer_reads"][landlord_id] == read.json()["last_read_at"]
    assert row["peer_reads"].get(student_id) is None
    assert client.post(endpoint + "/read", headers=_headers(stranger), json={}).status_code == 403

    slot = client.post("/api/v1/uploads/presign", headers=_headers(student),
                       json={"purpose": "chat_attachment", "content_type": "audio/webm"})
    assert slot.status_code == 200, slot.text
    data = slot.json()
    uploaded = client.put(urlparse(data["upload_url"]).path, content=b"test audio bytes",
                          headers={**_headers(student), **data["headers"]})
    assert uploaded.status_code == 200, uploaded.text
    media = {"body": "", "attachments": [{"object_key": data["object_key"], "name": "voice.weba", "duration": 2}]}
    assert client.post(endpoint, headers=_headers(landlord), json=media).status_code == 403
    voice = client.post(endpoint, headers=_headers(student), json=media)
    assert voice.status_code == 200, voice.text
    msg = voice.json()
    assert msg["attachments"][0]["mime_type"] == "audio/webm"
    assert msg["attachments"][0]["duration"] == 2
    history = client.get(endpoint, headers=_headers(landlord))
    assert history.status_code == 200
    assert any(m["id"] == msg["id"] and m["attachments"] for m in history.json())
    access = endpoint + f"/attachments/{msg['id']}/0"
    assert client.get(access, headers=_headers(stranger)).status_code == 403
    allowed = client.get(access, headers=_headers(landlord))
    assert allowed.status_code == 200, allowed.text
    url = urlparse(allowed.json()["url"])
    blob = client.get(url.path + "?" + url.query)
    assert blob.status_code == 200
    assert blob.content == b"test audio bytes"


def test_message_likes_replies_and_shared_pin(client):
    landlord, landlord_id = _register(client, "landlord")
    student, student_id = _register(client, "student")
    stranger, _ = _register(client, "student")
    prop = _create_property(client, landlord)
    assert client.post(f"/api/v1/properties/{prop['id']}/publish", headers=_headers(landlord)).status_code == 200
    thread = client.post("/api/v1/messages/conversations", headers=_headers(student), json={"property_id": prop["id"]}).json()["id"]
    endpoint = f"/api/v1/messages/conversations/{thread}"
    sent = client.post(endpoint, headers=_headers(student), json={"body": "Is the room available?"})
    assert sent.status_code == 200, sent.text
    mid = sent.json()["id"]
    like = f"{endpoint}/messages/{mid}/like"
    pin = f"{endpoint}/messages/{mid}/pin"
    assert client.get(f"{endpoint}/messages/{mid}", headers=_headers(stranger)).status_code == 403
    assert client.get(f"{endpoint}/messages/{mid}", headers=_headers(landlord)).json()["body"] == "Is the room available?"
    assert client.put(like, headers=_headers(stranger), json={"liked": True}).status_code == 403
    assert client.put(pin, headers=_headers(stranger), json={"pinned": True}).status_code == 403
    for _ in range(2):
        result = client.put(like, headers=_headers(landlord), json={"liked": True})
        assert result.status_code == 200, result.text
        assert result.json() == {"liked_by_me": True, "like_count": 1}
    visible = client.get(endpoint, headers=_headers(student)).json()[0]
    assert visible["like_count"] == 1 and not visible["liked_by_me"]
    assert client.put(like, headers=_headers(student), json={"liked": True}).json()["like_count"] == 2
    assert client.put(like, headers=_headers(landlord), json={"liked": False}).json()["like_count"] == 1
    response = client.post(endpoint, headers=_headers(landlord), json={"body": "Yes, it is.", "reply_to_id": mid})
    assert response.status_code == 200, response.text
    reply = response.json()
    assert reply["reply_to"]["id"] == mid
    assert reply["reply_to"]["body"] == "Is the room available?"
    assert next(m for m in client.get(endpoint, headers=_headers(student)).json() if m["id"] == reply["id"])["reply_to"]["sender_id"] == student_id
    assert client.put(pin, headers=_headers(landlord), json={"pinned": True}).json()["pinned_message"]["id"] == mid
    row = next(r for r in client.get("/api/v1/messages/conversations", headers=_headers(student)).json() if r["id"] == thread)
    assert row["pinned_message"]["id"] == mid
    next_pin = f"{endpoint}/messages/{reply['id']}/pin"
    assert client.put(next_pin, headers=_headers(student), json={"pinned": True}).json()["pinned_message"]["id"] == reply["id"]
    # Unpinning an older message cannot clear a newer pin.
    assert client.put(pin, headers=_headers(landlord), json={"pinned": False}).json()["pinned_message"]["id"] == reply["id"]
    assert client.put(next_pin, headers=_headers(landlord), json={"pinned": False}).json()["pinned_message"] is None
    other = client.post("/api/v1/messages/conversations", headers=_headers(stranger), json={"property_id": prop["id"]}).json()["id"]
    other_endpoint = f"/api/v1/messages/conversations/{other}"
    assert client.post(other_endpoint, headers=_headers(landlord), json={"body": "wrong chat", "reply_to_id": mid}).status_code == 404
    assert client.put(f"{other_endpoint}/messages/{mid}/pin", headers=_headers(landlord), json={"pinned": True}).status_code == 404


def test_chat_profiles_are_scoped_and_use_only_owned_avatars(client):
    landlord, owner = _register(client, "landlord")
    student, peer = _register(client, "student")
    outsider, _ = _register(client, "student")
    prop = _create_property(client, landlord)
    assert client.post(f"/api/v1/properties/{prop['id']}/publish", headers=_headers(landlord)).is_success
    slot = client.post("/api/v1/uploads/presign", headers=_headers(landlord),
                       json={"purpose": "avatar", "content_type": "image/png"}).json()
    avatar = {"avatar_object_key": slot["object_key"]}
    profile = client.patch("/api/v1/auth/me", headers=_headers(landlord), json=avatar).json()
    path = "/api/v1/messages/conversations"
    chat = client.post(path, headers=_headers(student), json={"property_id": prop["id"]}).json()
    profiles = chat["participant_profiles"]
    assert set(profiles) == {owner, peer}
    assert profiles[owner] == {
        "role": "landlord", "avatar_url": profile["avatar_url"],
        "identity_verified": False, "fanecto_verified": False,
        "verification_status": "unverified", "created_at": profile["created_at"],
    }
    assert profiles[owner]["avatar_url"].endswith(slot["object_key"])
    assert profiles[peer]["avatar_url"] is None
    assert client.get(path, headers=_headers(outsider)).json() == []
    assert client.get(path, headers=_headers(landlord)).json()[0]["participant_profiles"] == profiles
    # Legacy / untrusted profile keys must not enable impersonation or leak private keys.
    from app.services.messaging_service import _participant_avatar
    assert _participant_avatar(peer, slot["object_key"]) is None
    assert _participant_avatar(owner, slot["object_key"].replace("avatar/", "id_document/")) is None
    assert _participant_avatar(owner, "invalid") is None
