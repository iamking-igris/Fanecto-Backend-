"""Listed inspectors must be requestable with the ids the directory returns."""

from test_inspection_api import _auth, _published_property, _register


def _directory(client, token):
    resp = client.get("/api/v1/profiles/inspectors", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_listed_inspector_ids_can_be_requested(client):
    student_token, _ = _register(client, "student")
    landlord_token, _ = _register(client, "landlord")
    first_token, first = _register(client, "inspector")
    second_token, second = _register(client, "inspector")
    # Two inspector accounts can share a display name; each id must still book.
    client.patch(
        "/api/v1/auth/me",
        headers=_auth(first_token),
        json={"first_name": "Michael", "last_name": "Anyanwu"},
    )
    client.patch(
        "/api/v1/auth/me",
        headers=_auth(second_token),
        json={"first_name": "Michael", "last_name": "Anyanwu"},
    )
    prop_id = _published_property(client, landlord_token)
    rows = _directory(client, student_token)
    listed = {row["id"]: row for row in rows}
    assert first["id"] in listed and second["id"] in listed
    assert listed[first["id"]]["user_id"] == first["id"]
    assert listed[second["id"]]["user_id"] == second["id"]
    assert listed[first["id"]]["id"] != listed[second["id"]]["id"]
    assert listed[first["id"]]["user_id"] != listed[second["id"]]["user_id"]

    for inspector_id in (first["id"], second["id"]):
        booked = client.post(
            "/api/v1/inspections/requests",
            headers=_auth(student_token),
            json={"property_id": prop_id, "inspector_id": inspector_id},
        )
        assert booked.status_code == 200, booked.text
        assert booked.json()["inspector_id"] == inspector_id


def test_booking_accepts_user_id_and_profile_id_aliases(client):
    student_token, _ = _register(client, "student")
    landlord_token, _ = _register(client, "landlord")
    _, inspector = _register(client, "inspector")
    prop_id = _published_property(client, landlord_token)
    row = next(item for item in _directory(client, student_token) if item["id"] == inspector["id"])

    by_user = client.post(
        "/api/v1/inspections/requests",
        headers=_auth(student_token),
        json={"property_id": prop_id, "user_id": row["user_id"]},
    )
    assert by_user.status_code == 200, by_user.text
    assert by_user.json()["inspector_id"] == inspector["id"]

    other_token, _ = _register(client, "student")
    by_profile = client.post(
        "/api/v1/inspections/requests",
        headers=_auth(other_token),
        json={"property_id": prop_id, "inspector_profile_id": row["id"]},
    )
    assert by_profile.status_code == 200, by_profile.text
    assert by_profile.json()["inspector_id"] == inspector["id"]


def test_unknown_inspector_id_is_still_not_found(client):
    student_token, _ = _register(client, "student")
    landlord_token, _ = _register(client, "landlord")
    prop_id = _published_property(client, landlord_token)
    missing = client.post(
        "/api/v1/inspections/requests",
        headers=_auth(student_token),
        json={"property_id": prop_id, "inspector_id": "not-an-inspector"},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["message"] == "Inspector not found"
