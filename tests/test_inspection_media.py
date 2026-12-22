from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from app.services.inspection_media import render_report_media
from test_inspection_api import _auth, _full_chain, _register


def _upload(client, token, purpose, mime, payload):
    headers = _auth(token)
    slot = client.post("/api/v1/uploads/presign", headers=headers,
                       json={"purpose": purpose, "content_type": mime})
    assert slot.status_code == 200, slot.text
    data = slot.json()
    key = data["object_key"]
    assert data["public_url"] is None
    put = client.put(urlsplit(data["upload_url"]).path, content=payload,
                     headers={**headers, **data["headers"]})
    assert put.status_code == 200, put.text
    complete = client.post("/api/v1/uploads/complete", headers=headers,
                           json={"key": key, "purpose": purpose})
    assert complete.status_code == 200, complete.text
    assert complete.json()["public_url"] is None
    return key


def test_private_inspection_report_media_round_trip(client):
    ctx = _full_chain(client)
    student = _auth(ctx["seeker_token"])
    inspector = _auth(ctx["inspector_token"])
    landlord = _auth(ctx["landlord_token"])
    quote = "/api/v1/inspections/quotes/" + ctx["quote"]["id"]
    job = "/api/v1/inspections/" + ctx["inspection_id"]
    assert client.post(quote + "/respond", headers=student, json={"action": "accept"}).status_code == 200
    assert client.post(quote + "/pay", headers=student).status_code == 200
    assert client.post(job + "/access", headers=landlord, json={"decision": "approve"}).status_code == 200

    photo_bytes = b"\x89PNG\r\n\x1a\n photo test bytes"
    video_bytes = b"\x00\x00\x00\x18ftypmp42 video test bytes"
    photo = _upload(client, ctx["inspector_token"], "inspection_photo", "image/png", photo_bytes)
    video = _upload(client, ctx["inspector_token"], "inspection_video", "video/mp4", video_bytes)
    outsider_token, outsider = _register(client, "inspector")
    stolen = _upload(client, outsider_token, "inspection_photo", "image/png", photo_bytes)

    invalid = [
        ({"evidence": ["blob:https://fanecto.vercel.app/temporary"]}, 422),
        ({"videoUrl": "blob:https://fanecto.vercel.app/temporary"}, 422),
        ({"evidenceKeys": [stolen]}, 403),
        ({"evidenceKeys": [video]}, 422),
        ({"evidenceKeys": [f"inspection_photo/{ctx['inspector']['id']}/{uuid4()}.png"]}, 422),
    ]
    for body, status in invalid:
        rejected = client.post(job + "/report", headers=inspector, json={"body": body})
        assert rejected.status_code == status, rejected.text
        assert client.get(job, headers=inspector).json()["report_status"] != "ready"

    body = {"notes": "Visited", "evidenceKeys": [photo], "videoKey": video, "evidence": []}
    submitted = client.post(job + "/report", headers=inspector, json={"body": body})
    assert submitted.status_code == 200, submitted.text
    assert client.get(job + "/report", headers=_auth(outsider_token)).status_code == 403
    assert client.get("/api/v1/uploads/url", params={"key": photo}, headers=student).status_code == 403
    for viewer in (student, inspector, landlord):
        resp = client.get(job + "/report", headers=viewer)
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "private, no-store"
        report = resp.json()["body"]
        assert report["evidenceKeys"] == [photo]
        assert report["videoKey"] == video
        for link, content in [(report["evidence"][0], photo_bytes), (report["videoUrl"], video_bytes)]:
            url = urlsplit(link)
            assert url.query
            read = client.get(url.path + "?" + url.query)
            assert read.status_code == 200
            assert read.content == content
        video_url = urlsplit(report["videoUrl"])
        partial = client.get(video_url.path + "?" + video_url.query, headers={"Range": "bytes=0-7"})
        assert partial.status_code == 206
        assert partial.content == video_bytes[:8]


@pytest.mark.asyncio
async def test_legacy_blob_report_remains_readable_without_broken_links():
    report = await render_report_media({"notes": "Visited", "evidence": ["blob:old"], "videoUrl": "blob:old-video"}, str(uuid4()))
    assert report["notes"] == "Visited"
    assert report["evidence"] == []
    assert "videoUrl" not in report
    assert report["mediaUnavailable"] == {"legacy": 2, "temporary": 0}
