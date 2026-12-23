from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_roles
from app.database.session import get_db
from app.models.user import User
from app.schemas.auth import AdminUserPublic
from app.services import admin_service

router = APIRouter(prefix="/admin", tags=["admin"])


class StatusBody(BaseModel):
    status: str
    reason: str | None = None


class VerificationBody(BaseModel):
    verification_status: str


class AuditLogOut(BaseModel):
    """Stored audit_logs columns.

    The table has no actor_user_id, target_type, target_id, or JSON details
    column. `actor_id` is the acting user, `target` is a single string (today
    the affected user id), and `reason` is optional plain text.
    """

    id: str
    actor_id: str | None = None
    action: str
    target: str
    reason: str | None = None
    created_at: datetime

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
    return await admin_service.list_audit_logs(db, user=user, limit=limit)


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
from app.models.property import Property
from app.models.inspection import Inspection, InspectionQuote
from app.models.roommate import RoommateListing, RoommateConnection
from app.core.config import get_settings

RESOURCES = {
    "people": (User, "display_name role account_status verification_status fanecto_verified"),
    "listings": (Property, "title status verification_status owner_user_id"),
    "inspections": (Inspection, "status property_id inspector_id property_authorization_status report_status payout_status"),
    "quotes": (InspectionQuote, "status inspection_id total_payable"),
    "agreements": (AgentAgreement, "status landlord_id agent_id"),
    "rooms": (RoommateListing, "title status"),
    "connections": (RoommateConnection, "status"),
    "payments": (Payment, "amount status payer_id property_id inspection_id"),
    "rent": (RentPaymentRequest, "status property_id"),
    "refunds": (Refund, "amount status payment_id"),
    "payouts": (PayoutAccount, "status user_id"),
    "reviews": (Review, "rating comment hidden target_user_id"),
    "support": (SupportTicket, "subject category description status user_id"),
    "audit": (AuditLog, "actor_id action target reason"),
}


def controls(kind, item):
    if kind == "people" and item.role in ("landlord", "agent", "inspector"):
        if item.fanecto_verified:
            return {"revoke": ("fanecto_verified", False)}
        if item.account_status == "active":
            return {"award": ("fanecto_verified", True)}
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
                db: AsyncSession = Depends(get_db), admin: User = Depends(require_roles("admin"))):
    model, fields = resource(kind)
    stmt = select(model)
    if q.strip():
        stmt = stmt.where(or_(*(cast(getattr(model, f), String).icontains(q.strip(), autoescape=True)
                                for f in ["id", *fields])))
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = (await db.scalars(stmt.order_by(model.created_at.desc(), model.id).offset(page * 20).limit(20))).all()
    return {"total": total, "items": [
        {"id": row.id, "date": row.created_at, "actions": list(controls(kind, row)),
         "fields": {f: getattr(row, f) for f in fields}} for row in rows]}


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
    change = controls(kind, row).get(body.action)
    if change is None:
        raise HTTPException(409, "Action unavailable. Refresh the queue.")
    setattr(row, *change)
    db.add(AuditLog(actor_id=admin.id, action=f"{kind}.{body.action}", target=uid, reason=body.reason.strip()))
    await db.flush()
    return {"id": uid, "action": body.action}


@router.post("/diagnostics/{service}")
async def diagnose(service: str, db: AsyncSession = Depends(get_db),
                   admin: User = Depends(require_roles("admin"))):
    import time
    import httpx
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
        count = await db.scalar(select(func.count(User.id)).where(User.verification_status == "pending"))
        result = f"Manual review queue readable · {count} pending. No external ID lookup performed."
    elif service == "storage":
        result = "R2 credentials present · configuration only" if all((
            cfg.r2_account_id, cfg.r2_access_key_id, cfg.r2_secret_access_key, cfg.r2_bucket_name
        )) else "R2 configuration incomplete"
    elif service == "payments":
        result = "Payment credentials present · configuration only" if cfg.payment_secret_key else result
    elif cfg.email_provider.lower() == "resend" and cfg.email_api_key:
        if not admin.email_verified_at:
            raise HTTPException(409, "Verify your admin email first")
        try:
            async with httpx.AsyncClient(timeout=6) as client:
                response = await client.post("https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {cfg.email_api_key}"},
                    json={"from": cfg.email_from, "to": [admin.email],
                          "subject": "Fanecto service test", "text": "Test sent from Fanecto Admin."})
            result = "Accepted by Resend · check your inbox" if response.is_success else f"Rejected · HTTP {response.status_code}"
        except httpx.HTTPError:
            result = "Email provider unreachable or timed out"
    else:
        result = "No supported email adapter configured · set EMAIL_PROVIDER=resend and sender credentials"
    db.add(AuditLog(actor_id=admin.id, action="diagnostic." + service, target=service, reason=result))
    return {"result": result, "ms": round((time.monotonic() - start) * 1000), "at": now}
