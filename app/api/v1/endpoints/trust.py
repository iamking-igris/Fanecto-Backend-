"""Manual identity and property-authority review. No public evidence URLs."""
import asyncio
import base64
from datetime import datetime, timezone
import logging
from typing import Literal
from fastapi import APIRouter, Depends, Query, Request, Response
from botocore.exceptions import BotoCoreError
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.api.v1.endpoints.uploads import _parse_key, _require_owner, _read_stat
from app.core.exceptions import ConflictError, FanectoError, ForbiddenError, NotFoundError, ValidationAppError
from app.core.config import get_settings
from app.database.session import get_db
from app.integrations.storage.base import StorageError
from app.integrations.storage.factory import get_storage_provider
from app.integrations.storage.purposes import make_object_key, normalize_content_type, policy_for
from app.models.platform import AuditLog, Notification
from app.models.property import Property
from app.models.trust import TrustReview
from app.models.user import User
from app.services import trust
from app.services import trust_preview

router = APIRouter(prefix="/trust", tags=["trust"])
LIMIT = 20 * 1024 * 1024
# Direct document uploads hold bytes in memory; cap simultaneous transfers per worker.
_upload_slots = asyncio.Semaphore(3)
_preview_slots = asyncio.Semaphore(1)
logger = logging.getLogger(__name__)


class Evidence(BaseModel):
    kind: str = Field(max_length=40)
    key: str = Field(max_length=255)


class Submission(BaseModel):
    property_id: str | None = Field(default=None, max_length=36)
    business_registered: bool | None = None
    documents: list[Evidence] = Field(min_length=1, max_length=2)
    acknowledged: bool
    adult_confirmed: bool


class Decision(BaseModel):
    action: Literal["approve", "reject", "needs_info", "revoke"]
    revision: int = Field(ge=1)
    reason: str = Field(default="", max_length=1000)
    training_confirmed: bool = False
    evidence_confirmed: bool = False


def expected(role, scope, registered):
    if role not in trust.DOCUMENT_REVIEW_ROLES:
        raise ForbiddenError("Identity document review is not required for this account.")
    if scope != "identity":
        if role not in trust.PROVIDERS:
            raise ForbiddenError("Only property providers may submit authority evidence")
        return {"ownership_evidence" if role == "landlord" else "authority_evidence"}
    if role == "agent":
        if registered is None:
            raise ValidationAppError("Confirm whether you operate as a registered business")
        return {"nin_evidence", "cac_evidence"} if registered else {"nin_evidence"}
    return {"nin_evidence"}


def validate_document(data, mime):
    if not data or len(data) > LIMIT:
        raise ValidationAppError("Choose a nonempty document of up to 20 MB")
    # Require a plausible supported file signature, not merely the upload header.
    signatures = {"application/pdf": b"%PDF-", "image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n", "image/webp": b"RIFF"}
    if mime not in signatures or not data.startswith(signatures[mime]) or (mime == "image/webp" and data[8:12] != b"WEBP"):
        raise ValidationAppError("Choose a valid PDF, JPEG, PNG or WebP document")


def private_storage():
    settings = get_settings()
    store = get_storage_provider()
    if settings.is_production and (store.name != "r2" or
            settings.r2_bucket_name.strip() == settings.r2_public_bucket_name.strip()):
        raise FanectoError("Private verification storage is temporarily unavailable", code="verification_storage_unavailable", status_code=503)
    return store


def storage_failure():
    return FanectoError("Private verification storage is temporarily unavailable. Please try again.",
                        code="verification_storage_unavailable", status_code=502)


@router.post("/evidence")
async def upload_evidence(request: Request, response: Response, acknowledged: bool = False,
                          adult_confirmed: bool = False, user: User = Depends(get_current_user)):
    """Receive bounded evidence through Fanecto's API, not a browser-to-R2 PUT."""
    response.headers["Cache-Control"] = "private, no-store"
    if user.role not in trust.DOCUMENT_REVIEW_ROLES:
        raise ForbiddenError("Identity document review is not required for this account.")
    if not acknowledged or not adult_confirmed:
        raise ForbiddenError("Complete the verification consent steps or contact support before uploading.")
    store = private_storage()
    policy = policy_for("id_document")
    limit = min(LIMIT, policy.max_bytes)
    mime = normalize_content_type(request.headers.get("content-type"))
    if mime not in policy.content_types:
        raise ValidationAppError("Choose a PDF, JPEG, PNG or WebP document")
    if _upload_slots.locked():
        raise FanectoError("Verification uploads are busy. Try again shortly.", code="verification_upload_busy", status_code=429)
    async with _upload_slots:
        # Limit the stream even if Content-Length is missing or misleading.
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > limit:
                raise ValidationAppError("Document exceeds the upload size limit")
            data.extend(chunk)
        validate_document(data, mime)
        key = make_object_key("id_document", user.id, mime)
        try:
            await store.put_object_bytes(object_key=key, body=bytes(data), content_type=mime, public=False)
        except (StorageError, BotoCoreError):
            logger.warning("Private evidence upload failed")
            raise storage_failure() from None
        return {"object_key": key}


async def snapshot(source, destination, mime):
    store = private_storage()
    data = await store.get_object_bytes(object_key=source, public=False, max_bytes=LIMIT)
    validate_document(data, mime)
    # This purpose is intentionally not part of the public upload-policy registry.
    # No browser can request a PUT or overwrite a submitted copy.
    await store.put_object_bytes(object_key=destination, body=data, content_type=mime, public=False)


def view(row):
    return {"id": row.id, "role": row.role, "scope": row.scope, "status": row.status,
            "revision": row.revision, "reason": row.reason, "submitted_at": row.submitted_at,
            "reviewed_at": row.reviewed_at, "business_registered": row.business_registered,
            "documents": [d["kind"] for d in row.documents], "training_confirmed": row.training_confirmed}


@router.get("/me")
async def mine(response: Response, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    reviews = (await db.scalars(select(TrustReview).where(
        TrustReview.user_id == user.id, TrustReview.role == user.role))).all()
    props = []
    if user.role in trust.PROVIDERS:
        column = Property.owner_user_id if user.role == "landlord" else Property.agent_user_id
        props = (await db.scalars(select(Property).where(column == user.id, Property.deleted_at.is_(None)))).all()
    return {"role": user.role, "identity_required": user.role in trust.DOCUMENT_REVIEW_ROLES,
            "identity_approved": await trust.approved(db, user),
            "reviews": [view(r) for r in reviews],
            "properties": [{"id": p.id, "title": p.title, "status": p.status} for p in props]}


@router.post("/submissions")
async def submit(body: Submission, response: Response, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    if user.role not in trust.DOCUMENT_REVIEW_ROLES:
        raise ForbiddenError("Identity document review is not required for this account.")
    if not body.acknowledged:
        raise ValidationAppError("Acknowledge the verification notice before submitting")
    if not body.adult_confirmed:
        raise ValidationAppError("Contact Help & Support to arrange guardian-assisted verification before uploading documents.")
    store = private_storage()
    await db.refresh(user, with_for_update=True)
    scope = body.property_id or "identity"
    if scope != "identity":
        prop = await db.get(Property, scope)
        if not prop or prop.deleted_at or not ((user.role == "landlord" and prop.owner_user_id == user.id) or (
            user.role == "agent" and prop.agent_user_id == user.id)):
            raise ForbiddenError("You may only submit evidence for a property you own or manage")
    kinds = expected(user.role, scope, body.business_registered)
    if len(body.documents) != len(kinds) or {d.kind for d in body.documents} != kinds or len({d.key for d in body.documents}) != len(kinds):
        raise ValidationAppError("Submit all required documents for this account or property")
    previous = await trust.review_for(db, user, scope)
    if previous and previous.status in {"pending", "approved"}:
        raise ConflictError("This submission is already pending or approved")
    docs = []
    try:
        for evidence in body.documents:
            parsed = _parse_key(evidence.key)
            _require_owner(parsed, user)
            if parsed.purpose != "id_document":
                raise ValidationAppError("Use the private verification document upload")
            stat = await _read_stat(parsed)
            mime = normalize_content_type(stat.content_type)
            key = make_object_key("verification_evidence", user.id, mime)
            await snapshot(parsed.key, key, mime)
            docs.append({"kind": evidence.kind, "key": key, "source": parsed.key})
    except Exception as exc:
        for d in docs:
            try:
                await store.delete_object(object_key=d["key"], public=False)
            except Exception:
                logger.warning("Verification evidence cleanup failed; operations retry required")
        if isinstance(exc, (StorageError, BotoCoreError)):
            logger.warning("Private evidence snapshot failed")
            raise storage_failure() from None
        raise
    row = previous or TrustReview(user_id=user.id, role=user.role, scope=scope, revision=1)
    if previous:
        row.history = [*(row.history or []), {"revision": row.revision, "status": row.status, "documents": row.documents, "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None}]
        row.revision += 1
    row.documents = docs
    row.status = "pending"
    row.reason = None
    row.business_registered = body.business_registered if scope == "identity" and user.role == "agent" else None
    row.submitted_at = datetime.now(timezone.utc)
    row.reviewed_at = None
    row.reviewed_by = None
    row.training_confirmed = False
    if scope == "identity":
        user.verification_status = "pending"
        user.identity_document_label = "Manual identity review"
        user.identity_document_object_key = None
        if user.role == "inspector":
            user.inspector_activated = False
    db.add(row)
    await db.flush()
    db.add(AuditLog(actor_id=user.id, action="trust.submitted", target=row.id))
    # Commit the immutable evidence references before removing duplicate staged bytes.
    await db.commit()
    for doc in docs:
        try:
            await store.delete_object(object_key=doc["source"], public=False)
        except Exception:
            logger.warning("Verification staging cleanup failed; operations retry required")
    return view(row)


@router.get("/admin/queue")
async def queue(response: Response, status: str = "pending", offset: int = 0,
                role: str = "all", scope: Literal["all", "identity", "property"] = "all",
                db: AsyncSession = Depends(get_db), admin: User = Depends(require_roles("admin"))):
    response.headers["Cache-Control"] = "private, no-store"
    query = (select(TrustReview, User, Property.title).join(User, User.id == TrustReview.user_id)
             .outerjoin(Property, Property.id == TrustReview.scope))
    if status != "all":
        query = query.where(TrustReview.status == status)
    if status == "pending":
        query = query.where(trust.active_review_clause())
    if role == "student":
        query = query.where(TrustReview.role.in_(("student", "seeker")))
    elif role != "all":
        query = query.where(TrustReview.role == role)
    if scope != "all":
        query = query.where(TrustReview.scope == "identity" if scope == "identity" else TrustReview.scope != "identity")
    rows = (await db.execute(query.order_by(TrustReview.submitted_at.desc(), TrustReview.id).offset(max(0, offset)).limit(100))).all()
    return [{"review": view(r), "user_id": u.id, "name": u.display_name, "email": u.email,
             "property_title": title} for r, u, title in rows]


@router.get("/admin/{review_id}/document/{kind}")
async def document(review_id: str, kind: str, response: Response, db: AsyncSession = Depends(get_db),
                   admin: User = Depends(require_roles("admin"))):
    response.headers["Cache-Control"] = "private, no-store"
    row = await db.get(TrustReview, review_id)
    if row and row.role in trust.DOCUMENT_EXEMPT_ROLES:
        raise ConflictError("Historical student or seeker evidence is no longer available for routine review.")
    item = next((d for d in row.documents if d["kind"] == kind), None) if row else None
    if not item:
        raise NotFoundError("Document not found")
    store = private_storage()
    try:
        if not await store.stat_object(object_key=item["key"], public=False):
            raise NotFoundError("Document is no longer available")
        url = await store.create_download_url(object_key=item["key"], expires_in_seconds=120, public=False)
    except (StorageError, BotoCoreError):
        raise storage_failure() from None
    db.add(AuditLog(actor_id=admin.id, action="trust.document_access", target=row.id))
    return {"url": url}


@router.get("/admin/{review_id}/document/{kind}/preview")
async def document_preview(review_id: str, kind: str, response: Response,
                           revision: int = Query(ge=1), page: int = Query(default=1, ge=1, le=trust_preview.MAX_PAGES),
                           db: AsyncSession = Depends(get_db), admin: User = Depends(require_roles("admin"))):
    """Render a single page for an authenticated reviewer without exposing the source URL."""
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    row = await db.get(TrustReview, review_id)
    if row and row.role in trust.DOCUMENT_EXEMPT_ROLES:
        raise ConflictError("Historical student or seeker evidence is no longer available for routine review.")
    item = next((d for d in row.documents if d["kind"] == kind), None) if row else None
    if not item:
        raise NotFoundError("Document not found")
    if row.revision != revision:
        raise ConflictError("This submission has changed. Refresh the review before opening evidence.")
    if _preview_slots.locked():
        raise FanectoError("A document preview is being prepared. Please retry shortly.", code="verification_preview_busy", status_code=429)
    async with _preview_slots:
        store = private_storage()
        try:
            stat = await store.stat_object(object_key=item["key"], public=False)
            if not stat:
                raise NotFoundError("Document is no longer available")
            if not 0 < stat.size <= LIMIT:
                raise ValidationAppError("This document is outside the preview size limit.")
            mime = normalize_content_type(stat.content_type)
            data = await store.get_object_bytes(object_key=item["key"], public=False, max_bytes=LIMIT)
            if data is None:
                raise NotFoundError("Document is no longer available")
            validate_document(data, mime)
        except (StorageError, BotoCoreError):
            raise storage_failure() from None
        try:
            pages, jpeg = await trust_preview.render_page(data, mime, page)
        except trust_preview.PreviewDocumentError:
            raise ValidationAppError("This page could not be previewed. Request a readable, supported document with no more than 200 pages.") from None
        except trust_preview.PreviewUnavailable:
            raise FanectoError("Document preview is temporarily unavailable. Please retry.", code="verification_preview_unavailable", status_code=503) from None
        await db.refresh(row)
        if row.revision != revision:
            raise ConflictError("This submission has changed. Refresh the review before opening evidence.")
        db.add(AuditLog(actor_id=admin.id, action="trust.document_access", target=row.id))
        return {"page": page, "pages": pages, "mime": "image/jpeg",
                "image_base64": base64.b64encode(jpeg).decode("ascii")}


@router.post("/admin/{review_id}/decision")
async def decide(review_id: str, body: Decision, response: Response, db: AsyncSession = Depends(get_db),
                 admin: User = Depends(require_roles("admin"))):
    response.headers["Cache-Control"] = "private, no-store"
    row = await db.get(TrustReview, review_id)
    if not row:
        raise NotFoundError("Submission not found")
    if row.role in trust.DOCUMENT_EXEMPT_ROLES:
        raise ConflictError("This is a historical review. Student and seeker identity review is no longer required.")
    user = await db.get(User, row.user_id, with_for_update=True)
    await db.refresh(row, with_for_update=True)
    if not user or user.role != row.role or user.id == admin.id:
        raise ConflictError("Account role changed; a new submission is required")
    if row.revision != body.revision:
        raise ConflictError("The submission changed; refresh before reviewing")
    if body.action == "revoke":
        if row.status != "approved":
            raise ConflictError("Only an approved review may be revoked")
    elif row.status != "pending":
        raise ConflictError("Only a pending submission can be reviewed")
    if body.action != "approve" and not body.reason.strip():
        raise ValidationAppError("Provide a reason the applicant can act on")
    if body.action == "approve":
        if not body.evidence_confirmed:
            raise ValidationAppError("Confirm that you have reviewed every required document")
        if row.scope == "identity" and row.role == "inspector" and not body.training_confirmed:
            raise ValidationAppError("Confirm inspector onboarding and training first")
        if row.scope != "identity":
            prop = await db.get(Property, row.scope)
            if not prop or prop.deleted_at or (row.role == "landlord" and prop.owner_user_id != user.id) or (row.role == "agent" and prop.agent_user_id != user.id):
                raise ConflictError("The property assignment has changed")
        store = private_storage()
        try:
            for doc in row.documents:
                if not await store.stat_object(object_key=doc["key"], public=False):
                    raise ConflictError("Evidence unavailable; request a new submission")
        except (StorageError, BotoCoreError):
            raise storage_failure() from None
    row.status = {"approve": "approved", "reject": "rejected", "needs_info": "needs_info", "revoke": "revoked"}[body.action]
    row.revision += 1
    row.reason = body.reason.strip() or None
    row.reviewed_by = admin.id
    row.reviewed_at = datetime.now(timezone.utc)
    row.training_confirmed = row.role == "inspector" and row.scope == "identity" and body.action == "approve"
    if row.scope == "identity":
        user.verification_status = "verified" if row.status == "approved" else "rejected"
        if user.role == "inspector":
            user.inspector_activated = row.training_confirmed
    if row.status != "approved":
        await trust.pause_properties(db, user.id, row.scope)
    else:
        await trust.publish_first_approved_drafts(db, user=user, scope=row.scope, admin_id=admin.id)
    db.add(AuditLog(actor_id=admin.id, action="trust." + body.action, target=row.id))
    db.add(Notification(user_id=user.id, title="Verification update",
                        body="Your verification review has been updated. Open Settings to see the decision.",
                        kind="verification", link="/settings/verification"))
    await db.flush()
    return view(row)
