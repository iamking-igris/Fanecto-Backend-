"""Owner listing lifecycle: unpublish, soft-delete, images, visibility, rent."""

import os
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.database.session import get_session_factory
from app.integrations.storage.factory import get_storage_provider
from app.integrations.storage.local import object_path, save_local_upload
from app.models.property import Property
from app.models.user import User
from app.services.property_status import mark_property_rented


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


def _create(client, token: str, **overrides) -> dict:
    payload = {
        "title": "Lifecycle two bedroom flat",
        "description": "Near campus",
        "property_type": "flat",
        "state": "Lagos",
        "area": f"Area{uuid.uuid4().hex[:12]}",
        "address_line": "4 Campus Road",
        "latitude": 6.5,
        "longitude": 3.3,
        "rent_amount": 800_000,
        "rent_frequency": "annually",
        "bedrooms": 2,
        "bathrooms": 1,
    }
    payload.update(overrides)
    resp = client.post("/api/v1/properties", json=payload, headers=_headers(token))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _publish(client, token: str, property_id: str) -> dict:
    resp = client.post(
        f"/api/v1/properties/{property_id}/publish", headers=_headers(token)
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _ids(resp) -> set[str]:
    assert resp.status_code == 200, resp.text
    return {item["id"] for item in resp.json()}


def _rent_request(client, landlord_token: str, property_id: str, student_id: str, student_token: str) -> dict:
    resp = client.post(
        "/api/v1/payments/rent-requests",
        json={
            "property_id": property_id,
            "to_user_id": student_id,
            "annual_rent": 800_000,
            **offer(client, student_token, property_id),
        },
        headers=_headers(landlord_token),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _rented_notes(client, token: str) -> list[dict]:
    resp = client.get("/api/v1/notifications", headers=_headers(token))
    assert resp.status_code == 200, resp.text
    return [item for item in resp.json() if item["title"] == "Your listing is rented"]


async def _promote(user_id: str) -> None:
    factory = get_session_factory()
    async with factory() as db:
        user = await db.get(User, user_id)
        assert user is not None
        user.role = "admin"
        await db.commit()


def test_patch_updates_every_editable_field(client):
    token, _ = _register(client, "landlord")
    prop = _create(client, token)
    resp = client.patch(
        f"/api/v1/properties/{prop['id']}",
        json={
            "title": "Updated Gwarinpa duplex",
            "description": "Freshly described",
            "property_type": "duplex",
            "state": "FCT",
            "city": "Abuja",
            "area": "Gwarinpa",
            "address_line": "8 Map Road",
            "formatted_address": "8 Map Road, Gwarinpa, Abuja, Nigeria",
            "google_place_id": "ChIJabujaPatch",
            "latitude": 9.11,
            "longitude": 7.41,
            "rent_amount": 1_200_000,
            "rent_frequency": "monthly",
            "bedrooms": 3,
            "bathrooms": 2,
            "amenities": ["water", "power"],
            "status": "published",
        },
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["title"] == "Updated Gwarinpa duplex"
    assert body["description"] == "Freshly described"
    assert body["property_type"] == "duplex"
    assert body["state"] == "FCT"
    assert body["city"] == "Abuja"
    assert body["area"] == "Gwarinpa"
    assert body["address_line"] == "8 Map Road"
    assert body["formatted_address"] == "8 Map Road, Gwarinpa, Abuja, Nigeria"
    assert body["google_place_id"] == "ChIJabujaPatch"
    assert body["latitude"] == 9.11
    assert body["longitude"] == 7.41
    assert body["rent_amount"] == 1_200_000
    assert body["rent_frequency"] == "monthly"
    assert body["bedrooms"] == 3
    assert body["bathrooms"] == 2
    assert body["amenities"] == ["water", "power"]
    # Status is not an editable field. Publishing is a separate action.
    assert body["status"] == "draft"
    assert body["verification_status"] == "unverified"
    assert body["rented_by_user_id"] is None
    assert body["rented_at"] is None
    assert body["deleted_at"] is None


def test_owner_permissions_unpublish_and_republish(client):
    owner_token, _ = _register(client, "landlord")
    other_token, _ = _register(client, "landlord")
    agent_token, _ = _register(client, "agent")
    student_token, _ = _register(client, "student")
    admin_token, admin_id = _register(client, "landlord")
    client.portal.call(_promote, admin_id)

    prop = _create(client, owner_token)
    pid = prop["id"]

    resp = client.post(f"/api/v1/properties/{pid}/unpublish")
    assert resp.status_code == 401
    resp = client.post(f"/api/v1/properties/{pid}/unpublish", headers=_headers(student_token))
    assert resp.status_code == 403
    resp = client.post(f"/api/v1/properties/{pid}/unpublish", headers=_headers(other_token))
    assert resp.status_code == 403
    resp = client.post(f"/api/v1/properties/{pid}/unpublish", headers=_headers(agent_token))
    assert resp.status_code == 403
    # A draft is not on the market.
    resp = client.post(f"/api/v1/properties/{pid}/unpublish", headers=_headers(owner_token))
    assert resp.status_code == 409
    assert "published" in resp.json()["error"]["message"].lower()

    published = _publish(client, owner_token, pid)
    assert published["status"] == "published"
    assert published["published_at"]

    # Anonymous readers can open a published listing.
    resp = client.get(f"/api/v1/properties/{pid}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "published"

    resp = client.post(f"/api/v1/properties/{pid}/unpublish", headers=_headers(owner_token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "unpublished"
    # Idempotent.
    resp = client.post(f"/api/v1/properties/{pid}/unpublish", headers=_headers(owner_token))
    assert resp.status_code == 200
    assert resp.json()["status"] == "unpublished"

    assert pid not in _ids(client.get("/api/v1/properties"))
    assert pid not in _ids(client.get(f"/api/v1/properties?area={prop['area']}"))
    resp = client.get(f"/api/v1/properties/{pid}")
    assert resp.status_code == 404
    resp = client.get(f"/api/v1/properties/{pid}", headers=_headers(other_token))
    assert resp.status_code == 404
    resp = client.get(f"/api/v1/properties/{pid}", headers=_headers(owner_token))
    assert resp.status_code == 200
    assert resp.json()["status"] == "unpublished"
    assert pid in _ids(
        client.get("/api/v1/properties?mine=true", headers=_headers(owner_token))
    )

    # Admin may act on someone else's listing.
    again = _publish(client, admin_token, pid)
    assert again["status"] == "published"
    resp = client.post(f"/api/v1/properties/{pid}/unpublish", headers=_headers(admin_token))
    assert resp.status_code == 200
    assert resp.json()["status"] == "unpublished"

    restored = _publish(client, owner_token, pid)
    assert restored["status"] == "published"
    assert pid in _ids(client.get("/api/v1/properties", params={"area": prop["area"]}))


def test_soft_delete_hides_listing_and_blocks_active_rental(client):
    owner_token, _ = _register(client, "landlord")
    other_token, _ = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    prop = _create(client, owner_token, latitude=1.41, longitude=32.41)
    pid = prop["id"]
    area = prop["area"]

    resp = client.delete(f"/api/v1/properties/{pid}")
    assert resp.status_code == 401
    resp = client.delete(f"/api/v1/properties/{pid}", headers=_headers(student_token))
    assert resp.status_code == 403
    resp = client.delete(f"/api/v1/properties/{pid}", headers=_headers(other_token))
    assert resp.status_code == 403

    _publish(client, owner_token, pid)
    request = _rent_request(client, owner_token, pid, student_id, student_token)
    assert decide(client, student_token, request["id"]).status_code == 200
    paid = client.post(
        f"/api/v1/payments/rent-requests/{request['id']}/pay",
        headers=_headers(student_token),
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["status"] == "captured"

    rented = client.get(f"/api/v1/properties/{pid}", headers=_headers(owner_token))
    assert rented.status_code == 200
    assert rented.json()["status"] == "rented"
    assert rented.json()["rented_by_user_id"] == student_id
    assert rented.json()["rented_at"]

    resp = client.delete(f"/api/v1/properties/{pid}", headers=_headers(owner_token))
    assert resp.status_code == 409
    message = resp.json()["error"]["message"]
    assert "active paid rental" in message
    # Still rented, still visible to the owner, still absent from public search.
    assert client.get(f"/api/v1/properties/{pid}", headers=_headers(owner_token)).json()["status"] == "rented"
    assert pid in _ids(client.get("/api/v1/properties?mine=true", headers=_headers(owner_token)))
    assert pid not in _ids(client.get("/api/v1/properties", params={"area": area}))
    assert pid not in _ids(
        client.get(
            "/api/v1/properties",
            params={"lat": 1.41, "lng": 32.41, "radius_km": 5, "area": area},
        )
    )

    # Relisting ends the tenancy, and the listing can then be deleted.
    relisted = _publish(client, owner_token, pid)
    assert relisted["status"] == "published"
    assert relisted["rented_by_user_id"] is None
    assert relisted["rented_at"] is None
    assert pid in _ids(
        client.get(
            "/api/v1/properties",
            params={"lat": 1.41, "lng": 32.41, "radius_km": 5, "area": area},
        )
    )

    resp = client.delete(f"/api/v1/properties/{pid}", headers=_headers(owner_token))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body == {"id": pid, "status": "deleted", "deleted_at": body["deleted_at"]}
    assert body["deleted_at"]
    assert client.get(f"/api/v1/properties/{pid}", headers=_headers(owner_token)).status_code == 404
    assert client.get(f"/api/v1/properties/{pid}").status_code == 404
    assert pid not in _ids(client.get("/api/v1/properties?mine=true", headers=_headers(owner_token)))
    assert pid not in _ids(client.get("/api/v1/properties", params={"area": area}))
    # A deleted listing cannot be edited or republished.
    assert client.patch(
        f"/api/v1/properties/{pid}",
        json={"title": "Should stay deleted"},
        headers=_headers(owner_token),
    ).status_code == 404
    assert client.post(
        f"/api/v1/properties/{pid}/publish", headers=_headers(owner_token)
    ).status_code == 404
    assert client.delete(
        f"/api/v1/properties/{pid}", headers=_headers(owner_token)
    ).status_code == 404


def test_public_visibility_by_status(client):
    token, _ = _register(client, "landlord")
    other_token, _ = _register(client, "landlord")
    area = f"Vis{uuid.uuid4().hex[:12]}"
    origin = (1.25, 32.5)
    draft = _create(
        client, token, area=area, title="Visibility draft", latitude=origin[0], longitude=origin[1]
    )
    unpublished = _create(
        client,
        token,
        area=area,
        title="Visibility unpublished",
        latitude=origin[0] + 0.001,
        longitude=origin[1],
    )
    rented = _create(
        client,
        token,
        area=area,
        title="Visibility rented",
        latitude=origin[0] + 0.002,
        longitude=origin[1],
    )
    deleted = _create(
        client,
        token,
        area=area,
        title="Visibility deleted",
        latitude=origin[0] + 0.003,
        longitude=origin[1],
    )
    live = _create(
        client,
        token,
        area=area,
        title="Visibility published",
        latitude=origin[0] + 0.004,
        longitude=origin[1],
    )
    _publish(client, token, unpublished["id"])
    _publish(client, token, rented["id"])
    _publish(client, token, deleted["id"])
    _publish(client, token, live["id"])
    assert client.post(
        f"/api/v1/properties/{unpublished['id']}/unpublish", headers=_headers(token)
    ).status_code == 200

    student_token, student_id = _register(client, "student")
    request = _rent_request(client, token, rented["id"], student_id, student_token)
    assert decide(client, student_token, request["id"]).status_code == 200
    paid = client.post(
        f"/api/v1/payments/rent-requests/{request['id']}/pay",
        headers=_headers(student_token),
    )
    assert paid.status_code == 200, paid.text

    removed = client.delete(f"/api/v1/properties/{deleted['id']}", headers=_headers(token))
    assert removed.status_code == 200, removed.text

    params = {
        "area": area,
        "lat": origin[0],
        "lng": origin[1],
        "radius_km": 20,
    }
    public = _ids(client.get("/api/v1/properties", params=params))
    assert public == {live["id"]}
    assert _ids(client.get("/api/v1/properties", params={"area": area, "status": "draft"})) == set()
    assert _ids(client.get("/api/v1/properties", params={"area": area, "status": "rented"})) == set()

    mine = _ids(client.get("/api/v1/properties?mine=true", headers=_headers(token)))
    assert {draft["id"], unpublished["id"], rented["id"], live["id"]} <= mine
    assert deleted["id"] not in mine
    assert _ids(
        client.get(
            "/api/v1/properties?mine=true&status=rented", headers=_headers(token)
        )
    ) >= {rented["id"]}
    assert deleted["id"] not in _ids(
        client.get("/api/v1/properties?mine=true&status=deleted", headers=_headers(token))
    )

    for hidden in (draft, unpublished, rented, deleted):
        assert client.get(f"/api/v1/properties/{hidden['id']}").status_code == 404
        assert (
            client.get(
                f"/api/v1/properties/{hidden['id']}", headers=_headers(other_token)
            ).status_code
            == 404
        )
    # The student who paid can open the rented listing. It stays out of search.
    renter_view = client.get(
        f"/api/v1/properties/{rented['id']}", headers=_headers(student_token)
    )
    assert renter_view.status_code == 200, renter_view.text
    assert renter_view.json()["status"] == "rented"
    assert renter_view.json()["rented_by_user_id"] == student_id
    stranger_token, _ = _register(client, "student")
    assert (
        client.get(
            f"/api/v1/properties/{rented['id']}", headers=_headers(stranger_token)
        ).status_code
        == 404
    )
    assert rented["id"] not in _ids(client.get("/api/v1/properties", params=params))
    for visible in (draft, unpublished, rented):
        resp = client.get(f"/api/v1/properties/{visible['id']}", headers=_headers(token))
        assert resp.status_code == 200
        assert resp.json()["id"] == visible["id"]
    assert client.get(f"/api/v1/properties/{deleted['id']}", headers=_headers(token)).status_code == 404
    assert client.get(f"/api/v1/properties/{live['id']}").status_code == 200

    # A rented listing can be relisted.
    relisted = _publish(client, token, rented["id"])
    assert relisted["status"] == "published"
    assert relisted["rented_by_user_id"] is None
    assert rented["id"] in _ids(client.get("/api/v1/properties", params=params))


def test_image_delete_cover_and_reorder(client, monkeypatch):
    token, user_id = _register(client, "landlord")
    other_token, _ = _register(client, "landlord")
    prop = _create(client, token)
    pid = prop["id"]

    def _key() -> str:
        return f"property_image/{user_id}/{uuid.uuid4()}.jpg"

    key_a = _key()
    key_b = _key()
    save_local_upload(key_a, b"photo-a", "image/jpeg")
    save_local_upload(key_b, b"photo-b", "image/jpeg")
    assert object_path(key_a).is_file()

    def _attach(key: str) -> dict:
        resp = client.post(
            f"/api/v1/properties/{pid}/images",
            json={"object_key": key},
            headers=_headers(token),
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    image_a = _attach(key_a)
    image_b = _attach(key_b)
    assert image_a["sort_order"] == 0
    assert image_b["sort_order"] == 1

    resp = client.post(
        f"/api/v1/properties/{pid}/images/{image_b['id']}/cover",
        headers=_headers(other_token),
    )
    assert resp.status_code == 403
    resp = client.post(
        f"/api/v1/properties/{pid}/images/{image_b['id']}/cover",
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == image_b["id"]
    assert resp.json()["is_cover"] is True

    listing = client.get(f"/api/v1/properties/{pid}", headers=_headers(token)).json()
    covers = [img for img in listing["images"] if img["is_cover"]]
    assert [img["id"] for img in covers] == [image_b["id"]]

    resp = client.put(
        f"/api/v1/properties/{pid}/images/order",
        json={"image_ids": [image_b["id"]]},
        headers=_headers(token),
    )
    assert resp.status_code == 422
    resp = client.put(
        f"/api/v1/properties/{pid}/images/order",
        json={"image_ids": [image_b["id"], image_a["id"]]},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    assert [item["id"] for item in resp.json()] == [image_b["id"], image_a["id"]]
    assert [item["sort_order"] for item in resp.json()] == [0, 1]

    listing = client.get(f"/api/v1/properties/{pid}", headers=_headers(token)).json()
    assert [img["id"] for img in listing["images"]] == [image_b["id"], image_a["id"]]

    resp = client.delete(
        f"/api/v1/properties/{pid}/images/{image_b['id']}",
        headers=_headers(other_token),
    )
    assert resp.status_code == 403
    # Deleting the cover removes the object and promotes the remaining image.
    resp = client.delete(
        f"/api/v1/properties/{pid}/images/{image_b['id']}",
        headers=_headers(token),
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert not object_path(key_b).is_file()
    listing = client.get(f"/api/v1/properties/{pid}", headers=_headers(token)).json()
    assert [img["id"] for img in listing["images"]] == [image_a["id"]]
    assert listing["images"][0]["is_cover"] is True

    provider = get_storage_provider()

    async def _fail(*, object_key: str, public: bool = False) -> None:
        raise RuntimeError("storage down")

    monkeypatch.setattr(provider, "delete_object", _fail)
    resp = client.delete(
        f"/api/v1/properties/{pid}/images/{image_a['id']}",
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    listing = client.get(f"/api/v1/properties/{pid}", headers=_headers(token)).json()
    assert listing["images"] == []
    # The object stays when storage fails. The listing row is still gone.
    assert object_path(key_a).is_file()
    assert client.delete(
        f"/api/v1/properties/{pid}/images/{image_a['id']}",
        headers=_headers(token),
    ).status_code == 404


async def _set_listing_status(property_id: str, status: str) -> None:
    factory = get_session_factory()
    async with factory() as db:
        prop = await db.get(Property, property_id)
        assert prop is not None
        prop.status = status
        await db.commit()


def test_rent_requires_a_published_listing(client):
    landlord_token, _ = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    draft = _create(client, landlord_token, title="Draft cannot take rent")
    unpublished = _create(client, landlord_token, title="Hidden cannot take rent")
    _publish(client, landlord_token, unpublished["id"])
    assert client.post(
        f"/api/v1/properties/{unpublished['id']}/unpublish",
        headers=_headers(landlord_token),
    ).status_code == 200

    for prop in (draft, unpublished):
        resp = client.post(
            "/api/v1/payments/rent-requests",
            json={
                "property_id": prop["id"],
                "to_user_id": student_id,
                "annual_rent": 800_000,
                "months": 12, "conversation_id": "none", "period_start": "2031-01-01", "due_date": "2031-01-01",
            },
            headers=_headers(landlord_token),
        )
        assert resp.status_code == 409, resp.text
        assert "published" in resp.json()["error"]["message"]
        assert (
            client.get(
                f"/api/v1/properties/{prop['id']}", headers=_headers(landlord_token)
            ).json()["status"]
            != "rented"
        )

    # A request made while the listing is live cannot be paid after it is
    # taken down, and cannot be paid if it is still a draft.
    live = _create(client, landlord_token, title="Must stay published to pay")
    _publish(client, landlord_token, live["id"])
    request = _rent_request(client, landlord_token, live["id"], student_id, student_token)
    assert client.post(
        f"/api/v1/properties/{live['id']}/unpublish",
        headers=_headers(landlord_token),
    ).status_code == 200
    unpaid = client.post(
        f"/api/v1/payments/rent-requests/{request['id']}/pay",
        headers=_headers(student_token),
    )
    assert unpaid.status_code == 409, unpaid.text
    assert "published" in unpaid.json()["error"]["message"]
    assert (
        client.get(
            f"/api/v1/properties/{live['id']}", headers=_headers(landlord_token)
        ).json()["status"]
        == "unpublished"
    )
    assert _rented_notes(client, landlord_token) == []

    client.portal.call(_set_listing_status, live["id"], "draft")
    still_unpaid = client.post(
        f"/api/v1/payments/rent-requests/{request['id']}/pay",
        headers=_headers(student_token),
    )
    assert still_unpaid.status_code == 409, still_unpaid.text
    assert "published" in still_unpaid.json()["error"]["message"]
    body = client.get(
        f"/api/v1/properties/{live['id']}", headers=_headers(landlord_token)
    ).json()
    assert body["status"] == "draft"
    assert body["rented_by_user_id"] is None
    assert _rented_notes(client, landlord_token) == []


def test_rent_payment_marks_property_rented_once(client):
    landlord_token, _ = _register(client, "landlord")
    student_token, student_id = _register(client, "student")
    other_token, other_id = _register(client, "student")
    prop = _create(client, landlord_token, latitude=1.8, longitude=33.1)
    pid = prop["id"]
    area = prop["area"]
    _publish(client, landlord_token, pid)

    first = _rent_request(client, landlord_token, pid, student_id, student_token)
    second = _rent_request(client, landlord_token, pid, other_id, other_token)
    assert decide(client, student_token, first["id"]).status_code == 200
    paid = client.post(
        f"/api/v1/payments/rent-requests/{first['id']}/pay",
        headers=_headers(student_token),
    )
    assert paid.status_code == 200, paid.text
    payment_id = paid.json()["payment_id"]

    body = client.get(f"/api/v1/properties/{pid}", headers=_headers(landlord_token)).json()
    assert body["status"] == "rented"
    assert body["rented_by_user_id"] == student_id
    assert body["rented_at"]
    rented_at = body["rented_at"]
    assert pid not in _ids(client.get("/api/v1/properties", params={"area": area}))
    assert pid not in _ids(
        client.get(
            "/api/v1/properties",
            params={"area": area, "lat": 1.8, "lng": 33.1, "radius_km": 10},
        )
    )
    notes = _rented_notes(client, landlord_token)
    assert len(notes) == 1
    assert notes[0]["kind"] == "rent"
    assert pid in notes[0]["link"]

    # Unpublish does not clear an active tenancy. The landlord relists instead.
    held = client.post(
        f"/api/v1/properties/{pid}/unpublish", headers=_headers(landlord_token)
    )
    assert held.status_code == 409
    assert "relist" in held.json()["error"]["message"]

    # Same request again: no second payment, no second notification.
    again = client.post(
        f"/api/v1/payments/rent-requests/{first['id']}/pay",
        headers=_headers(student_token),
    )
    assert again.status_code == 409
    assert "awaiting" in again.json()["error"]["message"]
    # A different request cannot rent it out from under the first student.
    other_pay = client.post(
        f"/api/v1/payments/rent-requests/{second['id']}/pay",
        headers=_headers(other_token),
    )
    assert other_pay.status_code == 409
    assert "already rented" in other_pay.json()["error"]["message"]

    async def _retry_mark() -> str:
        factory = get_session_factory()
        async with factory() as db:
            result = await mark_property_rented(
                db, property_id=pid, renter_user_id=other_id
            )
            await db.commit()
            return result.rented_by_user_id or ""

    assert client.portal.call(_retry_mark) == student_id
    body = client.get(f"/api/v1/properties/{pid}", headers=_headers(landlord_token)).json()
    assert body["status"] == "rented"
    assert body["rented_by_user_id"] == student_id
    assert body["rented_at"] == rented_at
    assert len(_rented_notes(client, landlord_token)) == 1
    assert paid.json()["payment_id"] == payment_id


def test_inspection_and_roommate_fees_do_not_mark_rented(client):
    landlord_token, _ = _register(client, "landlord")
    seeker_token, _ = _register(client, "seeker")
    inspector_token, inspector = _register(client, "inspector")
    roommate_host_token, _ = _register(client, "student")
    roommate_seeker_token, _ = _register(client, "student")
    prop = _create(client, landlord_token)
    pid = prop["id"]
    _publish(client, landlord_token, pid)

    resp = client.post(
        "/api/v1/inspections/requests",
        json={"property_id": pid, "inspector_id": inspector},
        headers=_headers(seeker_token),
    )
    assert resp.status_code == 200, resp.text
    inspection_id = resp.json()["id"]
    scheduled = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    resp = client.post(
        "/api/v1/inspections/quotes",
        json={
            "inspection_id": inspection_id,
            "scheduled_at": scheduled,
            "inspection_fee": 20_000,
            "transport_fee": 5_000,
        },
        headers=_headers(inspector_token),
    )
    assert resp.status_code == 200, resp.text
    quote_id = resp.json()["id"]
    resp = client.post(
        f"/api/v1/inspections/quotes/{quote_id}/respond",
        json={"action": "accept"},
        headers=_headers(seeker_token),
    )
    assert resp.status_code == 200, resp.text
    resp = client.post(
        f"/api/v1/inspections/quotes/{quote_id}/pay",
        headers=_headers(seeker_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "captured"

    listing = client.post(
        "/api/v1/roommates/listings",
        json={
            "title": "Roommate near campus",
            "location": "Yaba",
            "contribution_ngn": 40_000,
        },
        headers=_headers(roommate_host_token),
    )
    assert listing.status_code == 200, listing.text
    connected = client.post(
        f"/api/v1/roommates/listings/{listing.json()['id']}/connect",
        headers=_headers(roommate_seeker_token),
    )
    assert connected.status_code == 200, connected.text
    connection_id = connected.json()["id"]
    assert connected.json()["paid"] is False
    approved = client.post(
        f"/api/v1/roommates/connections/{connection_id}/decide",
        json={"accept": True},
        headers=_headers(roommate_host_token),
    )
    assert approved.status_code == 200, approved.text
    paid = client.post(
        f"/api/v1/roommates/connections/{connection_id}/pay",
        headers=_headers(roommate_seeker_token),
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["paid"] is True

    body = client.get(f"/api/v1/properties/{pid}").json()
    assert body["status"] == "published"
    assert body["rented_by_user_id"] is None
    assert body["rented_at"] is None
    assert _rented_notes(client, landlord_token) == []
    assert pid in _ids(client.get("/api/v1/properties", params={"area": prop["area"]}))


def test_rental_columns_migration_keeps_existing_rows(tmp_path):
    db_path = tmp_path / "mig.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
    env["ENVIRONMENT"] = "development"
    root = Path(__file__).resolve().parents[1]
    alembic = [sys.executable, "-m", "alembic"]
    before = subprocess.run(
        [*alembic, "upgrade", "c4a8e1b09d27"],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert before.returncode == 0, before.stderr
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        INSERT INTO properties (
            id, owner_user_id, title, property_type, status, state, area,
            rent_amount, rent_frequency, verification_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "prop-existing",
            "user-existing",
            "Old listing",
            "flat",
            "published",
            "Lagos",
            "Yaba",
            500_000,
            "annually",
            "unverified",
            "2026-01-01 00:00:00",
            "2026-01-01 00:00:00",
        ),
    )
    conn.commit()
    conn.close()

    after = subprocess.run(
        [*alembic, "upgrade", "head"],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert after.returncode == 0, after.stderr
    conn = sqlite3.connect(db_path)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(properties)")}
        assert {"rented_by_user_id", "rented_at", "deleted_at"} <= columns
        row = conn.execute(
            """
            SELECT status, rented_by_user_id, rented_at, deleted_at
            FROM properties WHERE id = 'prop-existing'
            """
        ).fetchone()
        assert row == ("published", None, None, None)
        indexes = [item[1] for item in conn.execute("PRAGMA index_list(properties)")]
        assert "ix_properties_rented_by_user_id" in indexes
    finally:
        conn.close()
