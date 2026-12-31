from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_roles
from app.database.session import get_db
from app.models.user import User
from app.schemas.auth import AdminUserPublic
from app.services import admin_display, admin_search, admin_service
from app.services import admin_metrics, admin_moderation, admin_support
from app.services import dispute_service, platform_settings

router = APIRouter(prefix="/admin", tags=["admin"])


class StatusBody(BaseModel):
    status: str
    reason: str | None = None


class VerificationBody(BaseModel):
    verification_status: str


class AuditLogOut(BaseModel):
    """Stored audit_logs columns plus resolved labels for the console.

    The table has no actor_user_id, target_type, target_id, or JSON details
    column. `actor_id` is the acting user, `target` is a single string (today
    the affected user id), and `reason` is optional plain text.

    `title`, `subtitle`, and `display` are additive. `display.actor` is the
    acting user card; `display.target` is a human-readable resolution of
    `target` when it encodes a user, property, or other record id.
    """

    id: str
    actor_id: str | None = None
    action: str
    target: str
    reason: str | None = None
    created_at: datetime
    title: str | None = None
    subtitle: str | None = None
    display: dict | None = None

    model_config = {"from_attributes": True}


@router.get("/stats")
async def stats(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("admin")),
):
    return await admin_service.dashboard_stats(db, user=user)


@router.get("/audit-logs", response_model=list[AuditLogOut])
async def audit_logs(
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("admin")),
):
    """Newest audit rows first. Admin only."""
    rows = await admin_service.list_audit_logs(db, user=user, limit=limit)
    return await admin_display.present_audit_logs(db, rows)


@router.get("/users", response_model=list[AdminUserPublic])
async def users(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("admin")),
):
    rows = await admin_service.list_users(db, user=user)
    return [AdminUserPublic.model_validate(u) for u in rows]


@router.post("/users/{user_id}/status", response_model=AdminUserPublic)
async def set_status(
    user_id: str,
    body: StatusBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    u = await admin_service.set_user_status(
        db, admin=admin, user_id=user_id, status=body.status, reason=body.reason
    )
    return AdminUserPublic.model_validate(u)


@router.post("/users/{user_id}/verification", response_model=AdminUserPublic)
async def set_verification(
    user_id: str,
    body: VerificationBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    u = await admin_service.set_verification(
        db, admin=admin, user_id=user_id, verification_status=body.verification_status
    )
    return AdminUserPublic.model_validate(u)


@router.post("/inspectors/{user_id}/activate", response_model=AdminUserPublic)
async def activate_inspector(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    u = await admin_service.activate_inspector(db, admin=admin, user_id=user_id)
    return AdminUserPublic.model_validate(u)


# Explicit field and action allowlists keep secrets and documents out of the console.
from fastapi import HTTPException
from sqlalchemy import select, func, or_, cast, String
from pydantic import Field
from app.models.platform import AuditLog, Review, SupportTicket, AgentAgreement, RentPaymentRequest
from app.models.payment import Payment, Refund, PayoutAccount
from app.models.messaging import Conversation
from app.models.platform import Notification
from app.models.property import Property
from app.models.inspection import Inspection, InspectionQuote
from app.models.roommate import RoommateListing, RoommateConnection
from app.core.config import get_settings

RESOURCES = {
    "people": (User, "display_name role account_status verification_status fanecto_verified"),
    "users": (User, "display_name email role account_status verification_status fanecto_verified"),
    "identity": (User, "display_name role verification_status"),
    "badges": (User, "display_name role account_status verification_status fanecto_verified"),
    "agents": (User, "display_name role account_status verification_status fanecto_verified"),
    "admins": (User, "display_name role account_status"),
    "suspended": (User, "display_name role account_status"),
    "communications": (Conversation, "context property_id inspection_id restricted"),
    "announcements": (AuditLog, "actor_id action target reason"),
    "listings": (Property, "title status verification_status owner_user_id"),
    "inspections": (Inspection, "status property_id inspector_id property_authorization_status report_status payout_status"),
    "quotes": (InspectionQuote, "status inspection_id total_payable"),
    "agreements": (AgentAgreement, "status landlord_id agent_id"),
    "rooms": (RoommateListing, "title status"),
    "connections": (RoommateConnection, "status"),
    "payments": (Payment, "amount status kind provider fanecto_fee payer_id property_id inspection_id"),
    "rent": (RentPaymentRequest, "status property_id"),
    "refunds": (Refund, "amount status payment_id"),
    "payouts": (PayoutAccount, "status user_id"),
    "reviews": (Review, "rating comment hidden target_user_id"),
    "support": (SupportTicket, "subject category description status user_id"),
    "audit": (AuditLog, "actor_id action target reason"),
}


def controls(kind, item):
    if kind in ("people", "badges") and item.role in ("landlord", "agent", "inspector"):
        if item.fanecto_verified:
            return {"revoke": ("fanecto_verified", False)}
        if item.account_status == "active":
            return {"award": ("fanecto_verified", True)}
    if kind in ("users", "agents", "suspended") and item.role != "admin":
        if item.account_status == "active":
            return {
                "suspend": ("account_status", "suspended"),
                "restrict": ("account_status", "restricted"),
                "ban": ("account_status", "banned"),
            }
        if item.account_status in ("suspended", "restricted", "banned"):
            return {"restore access": ("account_status", "active")}
    if kind == "identity":
        # All decisions now use /trust/admin, including manual evidence checks.
        return {}
    if kind == "reviews":
        return {"restore" if item.hidden else "hide": ("hidden", not item.hidden)}
    if kind == "rooms" and item.status == "active":
        return {"pause": ("status", "paused")}
    if kind == "listings" and item.status == "published":
        return {"unpublish": ("status", "unpublished")}
    if kind == "support":
        return {k: ("status", v) for k, v in
                [("review", "reviewing"), ("resolve", "resolved"), ("reopen", "submitted")]
                if v != item.status and (k == "reopen") == (item.status == "resolved")}
    return {}


def resource(kind):
    if kind not in RESOURCES:
        raise HTTPException(404, "Unknown queue")
    model, fields = RESOURCES[kind]
    return model, fields.split()


@router.get("/operations/{kind}")
async def queue(kind: str, page: int = Query(0, ge=0), q: str = Query("", max_length=100),
                role: str = Query("", max_length=32), status: str = Query("", max_length=32),
                db: AsyncSession = Depends(get_db), admin: User = Depends(require_roles("admin"))):
    model, fields = resource(kind)
    stmt = select(model)
    if kind == "identity":
        stmt = stmt.where(User.verification_status != "unverified")
    elif kind == "badges":
        stmt = stmt.where(User.role.in_(["landlord", "agent", "inspector"]))
    elif kind == "agents":
        stmt = stmt.where(User.role == "agent")
    elif kind == "admins":
        stmt = stmt.where(User.role == "admin")
    elif kind == "suspended":
        stmt = stmt.where(User.account_status != "active")
    elif kind == "announcements":
        stmt = stmt.where(AuditLog.action == "announcement.publish")
    if model is User and role:
        stmt = stmt.where(User.role == role)
    if model is User and status:
        stmt = stmt.where((User.verification_status if kind == "identity" else User.account_status) == status)
    if q.strip():
        needle = q.strip()
        clauses = [cast(getattr(model, f), String).icontains(needle, autoescape=True)
                   for f in ["id", *fields]]
        clauses.extend(admin_display.related_search_clauses(kind, model, needle))
        stmt = stmt.where(or_(*clauses))
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = (await db.scalars(stmt.order_by(model.created_at.desc(), model.id).offset(page * 20).limit(20))).all()
    labels = await admin_display.present_rows(db, kind, list(rows))
    return {"total": total, "items": [
        {"id": row.id, "date": row.created_at, "actions": list(controls(kind, row)),
         "fields": {**{f: getattr(row, f) for f in fields}, **({"document_on_file": bool(row.identity_document_object_key)} if kind == "identity" else {})},
         "title": extra["title"], "subtitle": extra["subtitle"], "display": extra["display"]}
        for row, extra in zip(rows, labels)]}


class Decision(BaseModel):
    action: str
    reason: str = Field(max_length=500)


@router.post("/operations/{kind}/{uid}")
async def decide(kind: str, uid: str, body: Decision, db: AsyncSession = Depends(get_db),
                 admin: User = Depends(require_roles("admin"))):
    model, _ = resource(kind)
    if not body.reason.strip():
        raise HTTPException(422, "Provide a reason")
    row = await db.scalar(select(model).where(model.id == uid).with_for_update())
    if row is None:
        raise HTTPException(404, "Record missing")
    if kind == "agents" and row.role != "agent":
        raise HTTPException(404, "Agent missing")
    if kind == "suspended" and row.account_status == "active":
        raise HTTPException(409, "Account already active")
    change = controls(kind, row).get(body.action)
    if change is None:
        raise HTTPException(409, "Action unavailable. Refresh the queue.")
    if kind in ("users", "agents", "suspended"):
        await admin_service.set_user_status(db, admin=admin, user_id=uid, status=change[1], reason=body.reason.strip())
        return {"id": uid, "action": body.action}
    if kind == "identity":
        await admin_service.set_verification(db, admin=admin, user_id=uid, verification_status=change[1])
    else:
        setattr(row, *change)
    db.add(AuditLog(actor_id=admin.id, action=f"{kind}.{body.action}", target=uid, reason=body.reason.strip()))
    await db.flush()
    return {"id": uid, "action": body.action}


@router.post("/diagnostics/{service}")
async def diagnose(service: str, db: AsyncSession = Depends(get_db),
                   admin: User = Depends(require_roles("admin"))):
    import time
    start = time.monotonic()
    cfg = get_settings()
    if service not in {"database", "identity", "email", "storage", "payments"}:
        raise HTTPException(404, "Unknown service")
    # Limit outbound tests per administrator. No arbitrary URL, payload or recipient.
    from datetime import timedelta, timezone
    now = datetime.now(timezone.utc)
    if await db.scalar(select(AuditLog.id).where(
        AuditLog.actor_id == admin.id, AuditLog.action == "diagnostic." + service,
        AuditLog.created_at > now - timedelta(seconds=30)).limit(1)):
        raise HTTPException(429, "Wait 30 seconds before repeating a test")
    result = "Not configured"
    if service == "database":
        result = "Database query passed" if await db.scalar(select(1)) == 1 else "Query failed"
    elif service == "identity":
        from app.models.trust import TrustReview
        from app.services.trust import active_review_clause
        count = await db.scalar(select(func.count(TrustReview.id)).where(TrustReview.status == "pending", active_review_clause()))
        result = f"Manual review queue readable · {count} pending. No external ID lookup performed."
    elif service == "storage":
        result = "R2 credentials present · configuration only" if all((
            cfg.r2_account_id, cfg.r2_access_key_id, cfg.r2_secret_access_key, cfg.r2_bucket_name
        )) else "R2 configuration incomplete"
    elif service == "payments":
        result = "Payment credentials present · configuration only" if cfg.payment_secret_key else result
    else:
        from app.integrations.email.factory import email_config_issues, get_email_provider
        from app.integrations.email.resend import EmailProviderError
        from app.integrations.email.templates import build_email
        from app.services.email_delivery import origin
        issues = email_config_issues()
        if issues:
            result = "Email configuration incomplete · " + ", ".join(issues)
        else:
            # An admin-only, rate-limited test to the admin's own address must
            # work even before email verification is working.
            try:
                await get_email_provider().send(build_email(
                    to=admin.email, subject="Fanecto service test",
                    body="Your Fanecto email service is working. This test was requested from the Admin API Centre.",
                    category="diagnostic", site=origin(), first_name=admin.first_name,
                ))
                result = "Accepted by Resend · check your inbox"
            except EmailProviderError as exc:
                result = f"Resend rejected the request · HTTP {exc.status_code}"
            except Exception as exc:
                result = f"Email provider could not be reached · {type(exc).__name__}"
    db.add(AuditLog(actor_id=admin.id, action="diagnostic." + service, target=service, reason=result))
    return {"result": result, "ms": round((time.monotonic() - start) * 1000), "at": now}

@router.get("/metrics")
async def metrics(db: AsyncSession = Depends(get_db), admin: User = Depends(require_roles("admin"))):
    async def grouped(model, col):
        return {str(key): count for key, count in (await db.execute(select(col, func.count()).group_by(col))).all()}
    revenue = (await db.execute(select(Payment.provider, Payment.status, func.count(),
        func.coalesce(func.sum(Payment.amount), 0), func.coalesce(func.sum(Payment.fanecto_fee), 0))
        .group_by(Payment.provider, Payment.status))).all()
    return {"roles": await grouped(User, User.role), "verification": await grouped(User, User.verification_status),
            "listings": await grouped(Property, Property.status), "inspections": await grouped(Inspection, Inspection.status),
            "support": await grouped(SupportTicket, SupportTicket.status), "payments": await grouped(Payment, Payment.status),
            "refunds": await grouped(Refund, Refund.status),
            "revenue": [{"provider": provider or "unspecified", "status": status, "count": count,
                         "amount": amount, "fee": fee} for provider, status, count, amount, fee in revenue]}


@router.get("/configuration")
async def configuration(admin: User = Depends(require_roles("admin"))):
    cfg = get_settings()
    from app.integrations.email.factory import email_ready
    return {"email_provider": cfg.email_provider or "not configured", "email_ready": email_ready(), "payment_provider": cfg.payment_provider or "not configured",
            "rent_checkout": cfg.rent_checkout, "payout_test_enabled": cfg.payout_test_enabled,
            "payout_live_enabled": cfg.payout_live_enabled,
            "rental_fee_rate": platform_settings.platform_fee_pct() / 100.0,
            "inspection_platform_rate": platform_settings.inspector_fee_pct() / 100.0,
            "roommate_connection_fee_ngn": platform_settings.roommate_connection_fee_ngn(),
            "transport_split_policy": cfg.transport_split_policy}


class AnnouncementBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=1000)
    audience: str
    confirmed: bool = False
    send_email: bool = False


@router.post("/announcements")
async def announce(body: AnnouncementBody, db: AsyncSession = Depends(get_db), admin: User = Depends(require_roles("admin"))):
    if not body.confirmed or not body.title.strip() or not body.message.strip():
        raise HTTPException(422, "Confirm the announcement and enter a title and message")
    if body.audience not in {"all", "student", "seeker", "landlord", "agent", "inspector"}:
        raise HTTPException(422, "Invalid audience")
    from app.integrations.email.factory import email_ready
    from app.services.email_delivery import enqueue
    if body.send_email and (not email_ready() or not get_settings().email_transactional_enabled):
        raise HTTPException(409, "Email updates are unavailable. Publish in-app only or enable email delivery first.")
    stmt = select(User.id, User.email_verified_at, User.email_updates, User.role).where(User.account_status == "active", User.role != "admin")
    if body.audience != "all":
        stmt = stmt.where(User.role == body.audience)
    recipients = (await db.execute(stmt.limit(5001))).all()
    ids = [row.id for row in recipients]
    if len(ids) > 5000:
        raise HTTPException(409, "Audience exceeds 5000. Use a smaller audience.")
    if not ids:
        raise HTTPException(409, "No eligible recipients")
    db.add_all([Notification(user_id=uid, title=body.title.strip(), body=body.message.strip(), kind="announcement") for uid in ids])
    email_recipients = 0
    if body.send_email:
        for row in recipients:
            if row.email_verified_at and row.email_updates:
                dashboard = {"landlord": "/landlord", "agent": "/agent", "inspector": "/inspector/dashboard"}.get(row.role, "/dashboard")
                enqueue(db, row.id, "announcement", body.title.strip(), body.message.strip(), dashboard)
                email_recipients += 1
    db.add(AuditLog(actor_id=admin.id, action="announcement.publish", target=body.title.strip(),
                    reason=f"{body.audience} · {len(ids)} recipients · {email_recipients} email jobs queued"))
    await db.flush()
    return {"recipients": len(ids), "email_recipients": email_recipients}

@router.post("/identity/{uid}/document")
async def identity_document(uid: str, db: AsyncSession = Depends(get_db), admin: User = Depends(require_roles("admin"))):
    from app.api.v1.endpoints.uploads import _parse_key, _access_payload, _require_reader
    row = await db.get(User, uid)
    if not row or not row.identity_document_object_key:
        raise HTTPException(404, "No document on file")
    parsed = _parse_key(row.identity_document_object_key)
    _require_reader(parsed, admin)
    if parsed.policy.public or parsed.purpose != "id_document" or parsed.owner_id != uid:
        raise HTTPException(409, "Identity document must be private and owned by the account")
    payload = await _access_payload(parsed)
    db.add(AuditLog(actor_id=admin.id, action="identity.document.view", target=uid))
    return {"url": payload["url"]}


from app.services import admin_metrics, admin_moderation, admin_support


class UserPatchBody(BaseModel):
    display_name: str | None = None
    role: str | None = None
    account_status: str | None = None
    verification_status: str | None = None
    fanecto_verified: bool | None = None


class SuspendBody(BaseModel):
    reason: str
    duration_hours: int | None = None


class BanBody(BaseModel):
    reason: str


class RestoreBody(BaseModel):
    reason: str | None = None


class AdminCreateBody(BaseModel):
    email: str
    password: str = Field(min_length=10, max_length=128)
    display_name: str = Field(min_length=1, max_length=200)


class AdminMessageBody(BaseModel):
    body: str = Field(min_length=1, max_length=5000)
    support_ticket_id: str | None = None


class SupportReplyBody(BaseModel):
    body: str = Field(min_length=1, max_length=5000)
    status: str | None = None


@router.get("/overview")
async def overview(
    range: str = Query(default="30d"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_metrics.overview(db, user=admin, range_key=range)


@router.get("/analytics")
async def analytics(
    range: str = Query(default="30d"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_metrics.analytics(db, user=admin, range_key=range)


@router.get("/revenue")
async def revenue(
    range: str = Query(default="30d"),
    include_test: bool = Query(default=True),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_metrics.revenue(db, user=admin, range_key=range, include_test=include_test)


@router.get("/users/{user_id}")
async def user_profile(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_moderation.user_profile(db, admin=admin, user_id=user_id)


@router.patch("/users/{user_id}")
async def patch_user(
    user_id: str,
    body: UserPatchBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_moderation.patch_user(
        db, admin=admin, user_id=user_id, updates=body.model_dump(exclude_unset=True)
    )


@router.post("/users/{user_id}/suspend")
async def suspend_user(
    user_id: str,
    body: SuspendBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_moderation.suspend_user(
        db, admin=admin, user_id=user_id, reason=body.reason, duration_hours=body.duration_hours
    )


@router.post("/users/{user_id}/ban")
async def ban_user(
    user_id: str,
    body: BanBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_moderation.ban_user(db, admin=admin, user_id=user_id, reason=body.reason)


@router.post("/users/{user_id}/restore")
async def restore_user(
    user_id: str,
    body: RestoreBody | None = None,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_moderation.restore_user(
        db, admin=admin, user_id=user_id, reason=body.reason if body else None
    )


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: str,
    confirm: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_moderation.hard_delete_user(db, admin=admin, user_id=user_id, confirm=confirm)


@router.post("/users/{user_id}/message")
async def message_user(
    user_id: str,
    body: AdminMessageBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_support.send_admin_message(
        db, admin=admin, user_id=user_id, body=body.body, support_ticket_id=body.support_ticket_id
    )


@router.get("/admins")
async def list_admins(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_moderation.list_admins(db, admin=admin)


@router.post("/admins")
async def create_admin(
    body: AdminCreateBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_moderation.create_admin(
        db, admin=admin, email=body.email, password=body.password, display_name=body.display_name
    )


@router.post("/admins/{admin_id}/revoke")
async def revoke_admin(
    admin_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_moderation.revoke_admin(db, admin=admin, admin_id=admin_id)


@router.get("/support")
async def list_support(
    status: str = Query(default=""),
    q: str = Query(default=""),
    page: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_support.list_tickets(db, admin=admin, status=status, q=q, page=page)


@router.post("/support/{ticket_id}/reply")
async def reply_support(
    ticket_id: str,
    body: SupportReplyBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_support.reply_to_ticket(
        db, admin=admin, ticket_id=ticket_id, body=body.body, status=body.status
    )


class SettingsPatchBody(BaseModel):
    reason: str
    fees: dict | None = None
    inspections: dict | None = None
    refunds: dict | None = None
    listings: dict | None = None
    uploads: dict | None = None
    rent: dict | None = None
    platform: dict | None = None
    moderation: dict | None = None

    model_config = {"extra": "allow"}


class DisputeAssignBody(BaseModel):
    admin_id: str | None = None


class DisputeStatusBody(BaseModel):
    status: str
    priority: str | None = None
    note: str | None = None


class DisputeNoteBody(BaseModel):
    body: str


class DisputeMessageBody(BaseModel):
    body: str
    to: str = "both"


class DisputeResolveBody(BaseModel):
    outcome: str
    summary: str
    actions: dict | None = None


@router.get("/search")
async def admin_search_route(
    q: str = Query(default=""),
    limit: int = Query(default=5, ge=1, le=20),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await admin_search.search(db, q=q, limit=limit)


@router.get("/settings")
async def get_settings_route(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await platform_settings.settings_payload(db)


@router.patch("/settings")
async def patch_settings_route(
    body: dict,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    if not isinstance(body, dict):
        from app.core.exceptions import ValidationAppError

        raise ValidationAppError("Settings patch must be an object")
    return await platform_settings.patch_settings(db, admin=admin, patch=body)


@router.get("/settings/history")
async def settings_history_route(
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await platform_settings.settings_history(db, limit=limit)


@router.get("/disputes")
async def list_disputes(
    status: str = Query(default=""),
    type: str = Query(default=""),
    category: str = Query(default=""),
    priority: str = Query(default=""),
    q: str = Query(default=""),
    page: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await dispute_service.admin_list(
        db, admin=admin, status=status, type=type, category=category, priority=priority, q=q, page=page
    )


@router.get("/disputes/{dispute_id}")
async def get_dispute(
    dispute_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await dispute_service.admin_detail(db, admin=admin, dispute_id=dispute_id)


@router.post("/disputes/{dispute_id}/assign")
async def assign_dispute(
    dispute_id: str,
    body: DisputeAssignBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await dispute_service.assign(db, admin=admin, dispute_id=dispute_id, admin_id=body.admin_id)


@router.post("/disputes/{dispute_id}/status")
async def status_dispute(
    dispute_id: str,
    body: DisputeStatusBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await dispute_service.set_status(
        db, admin=admin, dispute_id=dispute_id, status=body.status, priority=body.priority, note=body.note
    )


@router.post("/disputes/{dispute_id}/note")
async def note_dispute(
    dispute_id: str,
    body: DisputeNoteBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await dispute_service.add_note(db, admin=admin, dispute_id=dispute_id, body=body.body)


@router.post("/disputes/{dispute_id}/message")
async def message_dispute(
    dispute_id: str,
    body: DisputeMessageBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await dispute_service.admin_message(
        db, admin=admin, dispute_id=dispute_id, body=body.body, to=body.to
    )


@router.post("/disputes/{dispute_id}/resolve")
async def resolve_dispute(
    dispute_id: str,
    body: DisputeResolveBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    return await dispute_service.resolve(
        db,
        admin=admin,
        dispute_id=dispute_id,
        body={"outcome": body.outcome, "summary": body.summary, "actions": body.actions or {}},
    )
