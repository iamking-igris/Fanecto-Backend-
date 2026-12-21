import sqlite3

from test_inspection_api import _full_chain
from test_property_units import _register, _headers, _create, _publish, _rent_and_pay


def sql(statement, *args):
    with sqlite3.connect("test_fanecto.db") as conn:
        conn.execute(statement, args)


def test_credit_both_parties_and_only_actual_customer_reviews(client):
    landlord, owner = _register(client, "landlord")
    _, agent = _register(client, "agent")
    token, student = _register(client, "student")
    other, stranger = _register(client, "student")
    path = "/api/v1/profiles/"
    get = lambda uid: client.get(path + uid, headers=_headers(token)).json()
    assert client.get(path + owner).status_code == 401
    assert client.get(path + stranger, headers=_headers(token)).status_code == 404
    client.patch("/api/v1/auth/me", headers=_headers(landlord),
                 json={"bio": "About me", "campus": "Yaba", "phone": "private"})
    prop = _create(client, landlord, total_units=2)["id"]
    sql("UPDATE properties SET agent_user_id=? WHERE id=?", agent, prop)
    _publish(client, landlord, prop)
    assert get(owner)["work"] == []
    payment = _rent_and_pay(client, landlord, token, student, prop).json()["payment_id"]
    assert get(owner)["completed"] == 1  # local mock totals mirror the real product during testing
    sql("UPDATE payments SET provider='test-real-provider' WHERE id=?", payment)
    sql("UPDATE properties SET agent_user_id=NULL WHERE id=?", prop)
    for uid in (owner, agent):
        profile = get(uid)
        assert profile["completed"] == 1
        assert not {"email", "phone", "identity_document_object_key"} & profile.keys()
        if uid == owner:
            assert profile["bio"] == "About me" and profile["campus"] == "Yaba"
        assert profile["reviewable"][0]["id"] == payment
        assert payment not in client.get(path + uid, headers=_headers(other)).text
        url = path + uid + "/reviews"
        body = {"work_id": payment, "rating": 5, "comment": "Helpful"}
        assert client.post(url, headers=_headers(other), json=body).status_code == 403
        assert client.post(url, headers=_headers(token), json=body).status_code == 201
        assert client.post(url, headers=_headers(token), json=body).status_code == 409
        assert get(uid)["rating"] == 5
        assert not get(uid)["reviewable"]
    sql("UPDATE reviews SET hidden=1 WHERE target_user_id=?", agent)
    assert get(agent)["reviews"] == [] and not get(agent)["reviewable"]
    sql("UPDATE payments SET status='refunded' WHERE id=?", payment)
    assert get(owner)["completed"] == 0 and not get(owner)["reviews"]


def test_inspector_needs_paid_report(client):
    ctx = _full_chain(client)
    header = _headers(ctx["seeker_token"])
    path = "/api/v1/profiles/" + ctx["inspector"]["id"]
    work = ctx["inspection_id"]
    quote = "/api/v1/inspections/quotes/" + ctx["quote"]["id"]
    base = "/api/v1/inspections/" + work
    body = {"work_id": work, "rating": 4}
    client.post(quote + "/respond", json={"action": "accept"}, headers=header)
    client.post(quote + "/pay", headers=header)
    sql("UPDATE payments SET provider='test-real-provider' WHERE inspection_id=?", work)
    assert client.post(path + "/reviews", headers=header, json=body).status_code == 403
    client.post(base + "/access", headers=_headers(ctx["landlord_token"]), json={"decision": "approve"})
    client.post(base + "/report", headers=_headers(ctx["inspector_token"]), json={"body": {"verdict": "ok"}})
    assert client.post(path + "/reviews", headers=header, json=body).status_code == 201
    result = client.get(path, headers=header).json()
    assert result["rating"] == 4 and result["completed"] == result["review_count"] == 1
    assert client.get(base, headers=header).json()["client_rating"] == 4
    assert client.post(path + "/reviews", headers=header, json=body).status_code == 409

