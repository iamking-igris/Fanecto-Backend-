"""Manual trust policy tests: synthetic evidence only, no real identity data."""
from urllib.parse import urlparse
from test_frontend_contract import _register, _auth, _db_exec
import uuid
import json
import pytest

ROOT = "/api/v1/trust"
PDF = b"%PDF-1.4\nSynthetic test evidence\n%%EOF"


def upload(client, headers, payload=PDF):
    result = client.post("/api/v1/uploads/presign", headers=headers,
                         json={"purpose": "id_document", "content_type": "application/pdf"})
    assert result.status_code == 200, result.text
    slot = result.json()
    result = client.put(urlparse(slot["upload_url"]).path, headers={
        **headers, "Content-Type": "application/pdf"}, content=payload)
    assert result.status_code == 200, result.text
    return slot["object_key"]


def test_authenticated_private_evidence_upload_and_queue_filters(client, monkeypatch):
    from app.api.v1.endpoints import trust as endpoint
    from app.integrations.storage.base import StorageError
    token, _ = _register(client, "landlord")
    h = {**_auth(token), "Content-Type": "application/pdf"}
    url = ROOT + "/evidence?acknowledged=true&adult_confirmed=true"
    assert client.post(url, content=PDF, headers={"Content-Type": "application/pdf"}).status_code == 401
    assert client.post(ROOT + "/evidence", headers=h, content=PDF).status_code == 403
    assert client.post(url, headers=h, content=b"invalid").status_code == 422
    assert client.post(url, headers=h, content=PDF + b"x" * endpoint.LIMIT).status_code == 422
    uploaded = client.post(url, headers=h, content=PDF)
    assert uploaded.status_code == 200, uploaded.text
    assert set(uploaded.json()) == {"object_key"}
    row = submit(client, _auth(token), {"nin_evidence": uploaded.json()["object_key"]})
    assert row.status_code == 200, row.text
    ops = admin(client)
    queue = ROOT + "/admin/queue"
    assert client.get(queue, headers=h).status_code == 403
    assert any(x["review"]["id"] == row.json()["id"] for x in client.get(queue + "?role=landlord&scope=identity", headers=ops).json())
    assert all(x["review"]["scope"] != "identity" for x in client.get(queue + "?scope=property", headers=ops).json())
    assert all(x["review"]["role"] in ("student", "seeker") for x in client.get(queue + "?role=student", headers=ops).json())
    store = endpoint.get_storage_provider()
    async def storage_error(**kwargs):
        raise StorageError("test-only storage failure")
    monkeypatch.setattr(store, "put_object_bytes", storage_error)
    failed = client.post(url, headers=h, content=PDF)
    assert failed.status_code == 502 and failed.json()["error"]["code"] == "verification_storage_unavailable"


def submit(client, headers, docs, **kwargs):
    return client.post(ROOT + "/submissions", headers=headers,
                       json={"acknowledged": True, "adult_confirmed": True, "documents": [{"kind": k, "key": v} for k, v in docs.items()], **kwargs})


def decision(client, headers, row, action="approve", **extra):
    return client.post(ROOT + "/admin/" + row["id"] + "/decision", headers=headers,
                       json={"action": action, "revision": row["revision"], "evidence_confirmed": True, **extra})


def admin(client):
    token, user = _register(client, "seeker")
    _db_exec("UPDATE users SET role='admin' WHERE id=?", (user["id"],))
    return _auth(token)


def property_draft(client, headers, title="Manual trust test"):
    result = client.post("/api/v1/properties", headers=headers, json={
        "title": title, "property_type": "studio", "state": "Lagos",
        "area": "Example", "rent_amount": 100000, "address_line": "Test address",
        "latitude": 6.4, "longitude": 3.4,
    })
    assert result.status_code == 200, result.text
    return result.json()["id"]


def test_landlord_identity_and_property_authority_are_both_required(client):
    token, user = _register(client, "landlord")
    h = _auth(token)
    ops = admin(client)
    pid = property_draft(client, h)
    publish = f"/api/v1/properties/{pid}/publish"
    assert client.post(publish, headers=h).status_code == 403
    key = upload(client, h)
    assert submit(client, h, {"nin_evidence": key}, acknowledged=False).status_code == 422
    assert submit(client, h, {"nin_evidence": key}, adult_confirmed=False).status_code == 422
    response = submit(client, h, {"nin_evidence": key})
    assert response.status_code == 200, response.text
    row = response.json()
    assert row["status"] == "pending"
    assert "key" not in str(row)
    assert client.get(ROOT + "/admin/queue", headers=h).status_code == 403
    assert decision(client, h, row).status_code == 403
    assert client.post(publish, headers=h).status_code == 403
    # Mutating a staged upload cannot mutate the immutable submitted snapshot.
    client.put(f"/api/v1/uploads/local/{key}", headers={**h, "Content-Type": "application/pdf"},
               content=b"%PDF-1.4 changed")
    url = client.get(ROOT + "/admin/" + row["id"] + "/document/nin_evidence", headers=ops)
    assert url.status_code == 200, url.text
    parsed = urlparse(url.json()["url"])
    assert client.get(parsed.path).status_code in (401, 403)
    assert client.get(parsed.path + "?" + parsed.query).content == PDF
    assert client.put(parsed.path.replace("/files/", "/uploads/local/"), headers={**h, "Content-Type": "application/pdf"},
                      content=b"%PDF-1.4 overwrite").status_code >= 400
    approved = decision(client, ops, row)
    assert approved.status_code == 200, approved.text
    assert client.post(publish, headers=h).status_code == 403
    proof = submit(client, h, {"ownership_evidence": upload(client, h)}, property_id=pid)
    assert proof.status_code == 200, proof.text
    assert decision(client, ops, proof.json()).status_code == 200
    # The first approval publishes without a second owner action.
    mine = client.get("/api/v1/properties/mine", headers=h).json()
    assert next(p for p in mine if p["id"] == pid)["status"] == "published"
    assert client.get(f"/api/v1/properties/{pid}").status_code == 200
    published = client.post(publish, headers=h)
    assert published.status_code == 200, published.text
    assert published.json()["status"] == "published"
    assert client.get(f"/api/v1/properties/{pid}").status_code == 200
    assert any(p["id"] == pid for p in client.get("/api/v1/properties").json())
    student_token, student = _register(client, "student")
    sh = _auth(student_token)
    opened = client.post("/api/v1/messages/conversations", headers=sh, json={"property_id": pid})
    assert opened.status_code == 200, opened.text
    conversation = opened.json()["id"]
    revoked = decision(client, ops, approved.json(), "revoke", reason="Review needs reopening")
    assert revoked.status_code == 200, revoked.text
    assert client.post(publish, headers=h).status_code == 403
    assert client.get(f"/api/v1/properties/{pid}").status_code == 404
    assert client.get("/api/v1/properties/mine", headers=h).json()[0]["status"] == "unpublished"
    assert client.get(ROOT + "/me", headers=h).json()["identity_approved"] is False
    assert client.post("/api/v1/messages/conversations", headers=sh, json={"property_id": pid}).status_code == 403
    assert client.post(f"/api/v1/messages/conversations/{conversation}", headers=h, json={"body": "Hello"}).status_code == 403
    assert client.post("/api/v1/payments/rent-requests", headers=h, json={
        "property_id": pid, "conversation_id": conversation, "to_user_id": student["id"],
        "annual_rent": 100000, "months": 12, "period_start": "2027-01-01", "due_date": "2027-01-01"}).status_code == 403
    # A pre-existing paid tenancy retains communication access.
    _db_exec("""INSERT INTO rent_payment_requests (id, property_id, from_user_id, to_user_id,
       annual_rent, fanecto_fee, total_payable, period_start, period_end, due_date,
       status, conversation_id, deposit) VALUES (?, ?, ?, ?, 100000, 5000, 105000,
       '2026-01-01', '2027-01-01', '2026-01-01', 'paid', ?, 0)""",
       (str(uuid.uuid4()), pid, user["id"], student["id"], conversation))
    msg = client.post(f"/api/v1/messages/conversations/{conversation}", headers=h, json={"body": "Hello"})
    assert msg.status_code == 200, msg.text



def test_auto_publish_waits_for_all_providers_and_preserves_manual_unpublish(client):
    lt, landlord = _register(client, "landlord")
    at, agent = _register(client, "agent")
    h, ah, ops = _auth(lt), _auth(at), admin(client)
    pid = property_draft(client, h)
    unrelated = property_draft(client, h, title="Unrelated draft")
    assert unrelated != pid
    _db_exec("UPDATE properties SET agent_user_id=? WHERE id=?", (agent["id"], pid))
    _db_exec("INSERT INTO agent_agreements (id, landlord_id, agent_id, property_id, proposer_id, status, commission_value, version) VALUES (?, ?, ?, ?, ?, 'active', 5, 1)",
             (str(uuid.uuid4()), landlord["id"], agent["id"], pid, landlord["id"]))
    def status(property_id):
        return next(p["status"] for p in client.get("/api/v1/properties/mine", headers=h).json()
                    if p["id"] == property_id)
    def approve(headers, kind, **kw):
        submitted = submit(client, headers, {kind: upload(client, headers)}, **kw)
        assert submitted.status_code == 200, submitted.text
        result = decision(client, ops, submitted.json())
        assert result.status_code == 200, result.text
        return result.json()
    # Approval order is intentionally reversed: property authorities first.
    approve(h, "ownership_evidence", property_id=pid)
    assert not any(p["id"] == pid for p in client.get(ROOT + "/me", headers=ah).json()["properties"])
    assert submit(client, ah, {"authority_evidence": upload(client, ah)}, property_id=pid).status_code == 403
    own = property_draft(client, ah, title="Agent-owned draft")
    approve(ah, "authority_evidence", property_id=own)
    assert status(pid) == "draft"
    approve(h, "nin_evidence")
    assert status(pid) == "draft"
    assert client.get(f"/api/v1/properties/{pid}").status_code == 404
    identity = approve(ah, "nin_evidence", business_registered=False)
    assert status(pid) == "published"
    managed = next(p for p in client.get("/api/v1/properties/mine", headers=ah).json() if p["id"] == pid)
    assert managed["owner_authority_approved"] is True
    assert next(p for p in client.get("/api/v1/properties/mine", headers=ah).json() if p["id"] == own)["status"] == "published"
    assert status(unrelated) == "draft"
    assert client.get(f"/api/v1/properties/{pid}").status_code == 200
    assert client.post(f"/api/v1/properties/{pid}/unpublish", headers=h).status_code == 200
    assert status(pid) == "unpublished"
    # A subsequent account review must not override the owner's choice.
    assert decision(client, ops, identity, "revoke", reason="Repeat review").status_code == 200
    approve(ah, "nin_evidence", business_registered=False)
    assert status(pid) == "unpublished"
    assert client.get(f"/api/v1/properties/{pid}").status_code == 404
    assert client.post(f"/api/v1/properties/{pid}/publish", headers=h).status_code == 200
    assert status(pid) == "published"

def test_agent_inspector_requirements_and_revision(client):
    ops = admin(client)
    a, _ = _register(client, "agent")
    h = _auth(a)
    key = upload(client, h)
    assert submit(client, h, {"nin_evidence": key}).status_code == 422
    assert submit(client, h, {"nin_evidence": key}, business_registered=True).status_code == 422
    row = submit(client, h, {"nin_evidence": key}, business_registered=False).json()
    assert row["status"] == "pending"
    review = decision(client, ops, row, "needs_info", reason="Submit a clearer copy")
    assert review.status_code == 200
    new = submit(client, h, {"nin_evidence": upload(client, h)}, business_registered=False).json()
    assert new["revision"] > row["revision"]
    assert decision(client, ops, row).status_code == 409
    assert decision(client, ops, new).status_code == 200
    i, _ = _register(client, "inspector")
    ih = _auth(i)
    inspector = submit(client, ih, {"nin_evidence": upload(client, ih)}).json()
    assert decision(client, ops, inspector).status_code == 422
    assert decision(client, ops, inspector, training_confirmed=True).status_code == 200
    assert client.get(ROOT + "/me", headers=ih).json()["identity_approved"] is True


@pytest.mark.parametrize("role", ["student", "seeker"])
def test_exempt_roles_do_not_submit_documents_or_receive_false_approval(client, role):
    token, user = _register(client, role)
    h = _auth(token)
    key = f"id_document/{user['id']}/{uuid.uuid4()}.pdf"
    assert client.post(ROOT + "/evidence?acknowledged=true&adult_confirmed=true",
                       headers={**h, "Content-Type": "application/pdf"}, content=PDF).status_code == 403
    assert client.post("/api/v1/uploads/presign", headers=h,
                       json={"purpose": "id_document", "content_type": "application/pdf"}).status_code == 403
    assert client.put("/api/v1/uploads/local/" + key,
                      headers={**h, "Content-Type": "application/pdf"}, content=PDF).status_code == 403
    assert client.post("/api/v1/uploads/complete", headers=h,
                       json={"purpose": "id_document", "key": key}).status_code == 403
    assert submit(client, h, {"basic_identity": key}).status_code == 403
    assert client.post("/api/v1/auth/me/identity-verification", headers=h, json={}).status_code == 409
    profile = client.get(ROOT + "/me", headers=h).json()
    assert profile["identity_required"] is False
    assert profile["identity_approved"] is False
    assert profile["reviews"] == []


@pytest.mark.parametrize("role", ["student", "seeker"])
def test_historical_review_is_preserved_but_no_longer_actionable(client, role):
    token, user = _register(client, role)
    rid = str(uuid.uuid4())
    _db_exec("""INSERT INTO trust_reviews (id,user_id,role,scope,status,documents,history,revision,training_confirmed)
        VALUES (?,?,?,?,?,?,?,?,?)""", (rid, user["id"], role, "identity", "pending",
        json.dumps([{"kind":"basic_identity","key":"verification_evidence/synthetic/test.pdf"}]), "[]", 1, False))
    ops = admin(client)
    pending = client.get(ROOT + "/admin/queue?role=student&status=pending", headers=ops)
    assert pending.status_code == 200, pending.text
    assert all(r["review"]["id"] != rid for r in pending.json())
    history = client.get(ROOT + "/admin/queue?role=student&status=all", headers=ops)
    row = next(r["review"] for r in history.json() if r["review"]["id"] == rid)
    assert row["status"] == "pending"
    assert decision(client, ops, row).status_code == 409
    path = ROOT + "/admin/" + rid + "/document/basic_identity"
    assert client.get(path, headers=ops).status_code == 409
    assert client.get(path + "/preview", headers=ops, params={"revision": 1}).status_code == 409
    profile = client.get(ROOT + "/me", headers=_auth(token)).json()
    assert profile["identity_required"] is False
    assert profile["identity_approved"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["student", "seeker"])
async def test_exempt_roles_pass_document_gate_only_when_active(role):
    from types import SimpleNamespace
    from app.services.trust import require_identity
    from app.services.trust import ForbiddenError

    await require_identity(None, SimpleNamespace(role=role, account_status="active"))
    with pytest.raises(ForbiddenError):
        await require_identity(None, SimpleNamespace(role=role, account_status="suspended"))


def test_legacy_endpoint_and_admin_status_cannot_bypass_review(client):
    token, user = _register(client, "agent")
    h = _auth(token)
    ops = admin(client)
    assert client.post("/api/v1/auth/me/identity-verification", headers=h, json={}).status_code == 409
    resp = client.patch("/api/v1/admin/users/" + user["id"], headers=ops, json={"verification_status": "verified"})
    assert resp.status_code == 403, resp.text
    pid = property_draft(client, h)
    assert client.post(f"/api/v1/properties/{pid}/publish", headers=h).status_code == 403


def test_admin_private_document_preview(client):
    import base64
    import io
    import sqlite3
    import os
    from PIL import Image

    token, _ = _register(client, "landlord")
    h = _auth(token)
    ops = admin(client)
    first = Image.new("RGB", (160, 200), "white")
    second = Image.new("RGB", (160, 200), "blue")
    pdf = io.BytesIO()
    first.save(pdf, format="PDF", save_all=True, append_images=[second])
    row = submit(client, h, {"nin_evidence": upload(client, h, pdf.getvalue())}).json()
    path = ROOT + "/admin/" + row["id"] + "/document/nin_evidence/preview"
    params = {"revision": row["revision"], "page": 2}
    assert client.get(path, params=params).status_code == 401
    assert client.get(path, headers=h, params=params).status_code == 403
    assert client.get(path.replace("nin_evidence", "unknown"), headers=ops, params=params).status_code == 404
    assert client.get(path, headers=ops, params={**params, "revision": row["revision"] + 1}).status_code == 409
    result = client.get(path, headers=ops, params=params)
    assert result.status_code == 200, result.text[:500]
    assert "no-store" in result.headers["cache-control"]
    data = result.json()
    assert set(data) == {"page", "pages", "mime", "image_base64"}
    assert (data["page"], data["pages"], data["mime"]) == (2, 2, "image/jpeg")
    with Image.open(io.BytesIO(base64.b64decode(data["image_base64"]))) as preview:
        assert preview.format == "JPEG"
        r, g, b = preview.getpixel((preview.width // 2, preview.height // 2))
        assert b > 230 and r < 25 and g < 25
    assert client.get(path, headers=ops, params={**params, "page": 3}).status_code == 422
    with sqlite3.connect(os.environ["DATABASE_URL"].split("///", 1)[1]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE target=? AND action='trust.document_access'", (row["id"],)).fetchone()[0] == 1
    assert decision(client, ops, row).status_code == 200
    assert client.get(path, headers=ops, params=params).status_code == 409

    token, _ = _register(client, "landlord")
    h = _auth(token)
    png = io.BytesIO()
    first.save(png, format="PNG")
    uploaded = client.post(ROOT + "/evidence?acknowledged=true&adult_confirmed=true",
                           headers={**h, "Content-Type": "image/png"}, content=png.getvalue())
    assert uploaded.status_code == 200, uploaded.text
    row = submit(client, h, {"nin_evidence": uploaded.json()["object_key"]}).json()
    path = ROOT + "/admin/" + row["id"] + "/document/nin_evidence/preview"
    response = client.get(path, headers=ops, params={"revision": row["revision"]})
    assert response.status_code == 200, response.text[:500]
    assert response.json()["pages"] == 1

    token, _ = _register(client, "landlord")
    h = _auth(token)
    row = submit(client, h, {"nin_evidence": upload(client, h)}).json()
    path = ROOT + "/admin/" + row["id"] + "/document/nin_evidence/preview"
    assert client.get(path, headers=ops, params={"revision": row["revision"]}).status_code == 422
