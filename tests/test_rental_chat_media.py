"""Rental chat receipt and private attachment integration regression tests."""
from urllib.parse import urlparse

from test_properties_api import _register, _headers, _create_property


def test_rental_chat_read_receipt_and_private_media(client):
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
