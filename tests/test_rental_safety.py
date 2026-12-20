import io
import sqlite3
from datetime import timedelta
from urllib.parse import urlparse

import pytest
from PIL import Image, ImageDraw, ImageFont

from app.services import rental_media, rental_safety
from app.services.rental_filter import detect
from test_property_units import _headers, _register
from test_rent_agreement import setup, send

ME = "/api/v1/messages/standing"
ADMIN = "/api/v1/admin/rental-safety"


def admin_user(client):
    token, uid = _register(client, "student")
    with sqlite3.connect("test_fanecto.db") as con:
        con.execute("update users set role='admin' where id=?", (uid,))
    return _headers(token)


def thread(payload):
    return "/api/v1/messages/conversations/" + payload["conversation_id"]


@pytest.mark.parametrize("text", ["Call 0803 123 4567", "zero eight zero three one two three four five six seven",
                                  "WhatsApp me", "IG: myhandle", "wa dot me/2348012345678",
                                  "₦250000. Transfer to my Kuda 1234567890", "DM @host", "0803-123-45-67"])
def test_detect(text):
    assert detect(text)


@pytest.mark.parametrize("text", ["₦250,000 plus ₦20,000", "5 Campus Road at 10:30", "Payment reference: 1234567890"])
def test_benign(text):
    assert not detect(text)


def test_scope_notes_and_retries(client):
    owner, student, payload = setup(client)
    url = thread(payload)
    number = "Call 08031234567"
    for token in (student, owner, owner):
        assert client.post(url, headers=_headers(token), json={"body": number}).status_code == 422
    assert client.get(url, headers=_headers(student)).json() == []
    assert client.get(ME, headers=_headers(student)).status_code == 403
    assert client.get(ADMIN, headers=_headers(owner)).status_code == 403
    assert client.get(ME, headers=_headers(owner)).json()["flags"] == 1
    assert send(client, owner, {**payload, "notes": "Transfer to Kuda 1234567890"}).status_code == 422
    assert client.get(ME, headers=_headers(owner)).json()["flags"] == 2
    for role, status in (("student", 422), ("seeker", 200)):
        token, _ = _register(client, role)
        first = client.post("/api/v1/messages/conversations", headers=_headers(token),
                            json={"property_id":payload["property_id"], "body":number})
        assert first.status_code == status


def test_suspension_ban_restore(client, monkeypatch):
    owner, _, payload = setup(client)
    headers = _headers(owner)
    admin = admin_user(client)
    stamp = rental_safety.now()
    monkeypatch.setattr(rental_safety, "now", lambda: stamp)
    for i in range(12):
        stamp += timedelta(seconds=1)
        assert client.post(thread(payload), headers=headers, json={"body":f"Call 080312345{i:02}"}).status_code == 422
        info = client.get(ME, headers=headers).json()
        assert info["flags"] == (i+1)%4
        if (i+1)%4 == 0:
            assert info["status"] == ("banned" if i==11 else "suspended")
            assert client.post(thread(payload), headers=headers, json={"body":"Hi"}).status_code == 403
            assert client.get("/api/v1/payments/history", headers=headers).status_code == 200
            stamp += timedelta(hours=73)
    assert client.get(ME, headers=headers).json()["status"] == "banned"
    url = ADMIN+"/"+info["id"]
    assert client.post(url, headers=admin, json={"action":"restore","reason":"Appeal accepted"}).json()["status"] == "active"
    assert client.post(thread(payload), headers=headers, json={"body":"Hi"}).status_code == 200
    assert client.post(url, headers=admin, json={"action":"ban","reason":"Policy breach"}).json()["status"] == "banned"


def test_media_review_appeal(client, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "chat_media_screening_enabled", True)
    owner, student, payload = setup(client)
    headers = _headers(owner)
    admin = admin_user(client)
    url = thread(payload)
    def upload(mime):
        slot = client.post("/api/v1/uploads/presign", headers=headers, json={
            "purpose":"chat_attachment","content_type":mime}).json()
        assert client.put(urlparse(slot["upload_url"]).path, headers={**headers, **slot["headers"]},
                          content=b"fixture").status_code == 200
        return {"attachments":[{"object_key":slot["object_key"],"name":"file"}]}
    def fail(*args):
        raise RuntimeError()
    monkeypatch.setattr(rental_media, "extract", fail)
    assert client.post(url,headers=headers,json=upload("audio/webm")).status_code == 422
    assert client.get(ME,headers=headers).json()["cases"] == []
    monkeypatch.setattr(rental_media,"extract",lambda *_:"Call 08031234567")
    for mime in ("audio/webm","image/png"):
        assert client.post(url,headers=headers,json=upload(mime)).status_code == 422
    assert client.get(url,headers=_headers(student)).json() == []
    info = client.get(ME,headers=headers).json()
    assert info["flags"] == 0 and len(info["cases"]) == 2
    assert "08031234567" not in str(info)
    assert any(row["id"]==info["id"] for row in client.get(ADMIN,headers=admin).json())
    cid = info["cases"][0]["id"]
    def decide(action):
        return client.post(ADMIN+"/"+info["id"], headers=admin, json={
            "action":action, "case_id":cid, "reason":"Review of appeal"}).json()
    assert decide("confirm")["flags"] == 1
    assert client.post(ME+"/"+cid+"/appeal",headers=headers,json={"reason":"Wrong result"}).status_code == 200
    assert decide("dismiss")["flags"] == 0


def test_real_ocr():
    import shutil
    if not shutil.which("tesseract"):
        pytest.skip("Tesseract unavailable")
    image = Image.new("RGB",(760,120),"white")
    ImageDraw.Draw(image).text((20,20),"Call 08031234567",font=ImageFont.load_default(size=64),fill="black")
    buf = io.BytesIO()
    image.save(buf,"PNG")
    assert detect(rental_media.extract(buf.getvalue(),"image/png"))


def test_paused_media_scanner_allows_attachments_but_blocks_text(client, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "chat_media_screening_enabled", False)
    owner, student, payload = setup(client)
    url = thread(payload)

    def unavailable(*args):
        pytest.fail("OCR or voice extraction must not run while paused")

    monkeypatch.setattr(rental_media, "extract", unavailable)

    def upload(token, mime, name="attachment"):
        headers = _headers(token)
        slot = client.post("/api/v1/uploads/presign", headers=headers, json={
            "purpose": "chat_attachment", "content_type": mime,
        }).json()
        assert client.put(urlparse(slot["upload_url"]).path, headers={**headers, **slot["headers"]},
                          content=b"media fixture").status_code == 200
        return {"object_key": slot["object_key"], "name": name}

    for token, peer in ((owner, student), (student, owner)):
        for mime in ("image/png", "audio/webm"):
            attachment = upload(token, mime)
            response = client.post(url, headers=_headers(token), json={"attachments": [attachment]})
            assert response.status_code == 200, response.text
            message = response.json()
            assert message["attachments"][0]["mime_type"] == mime
            link = client.get(url + f"/attachments/{message['id']}/0", headers=_headers(peer))
            assert link.status_code == 200, link.text
            storage_url = urlparse(link.json()["url"])
            assert client.get(storage_url.path + "?" + storage_url.query).content == b"media fixture"

    headers = _headers(owner)
    assert client.get(ME, headers=headers).json()["flags"] == 0
    safe_media = upload(owner, "image/png")
    response = client.post(url, headers=headers, json={"body": "Call 08031234567", "attachments": [safe_media]})
    assert response.status_code == 422
    assert client.get(ME, headers=headers).json()["flags"] == 1
    filename = upload(owner, "audio/webm", "Call 08031234568")
    assert client.post(url, headers=headers, json={"attachments": [filename]}).status_code == 422
    assert client.get(ME, headers=headers).json()["flags"] == 1
    document = upload(owner, "application/pdf")
    assert client.post(url, headers=headers, json={"attachments": [document]}).status_code == 422
