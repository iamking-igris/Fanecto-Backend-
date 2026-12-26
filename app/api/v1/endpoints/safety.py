from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_roles
from app.core.exceptions import ConflictError, NotFoundError, ValidationAppError
from app.database.session import get_db
from app.models.messaging import RentalIncident as Case
from app.models.platform import AuditLog, Notification
from app.models.user import User
from app.services import rental_safety
from app.services.admin_display import user_card
from app.services.rental_safety import history, standing, summary

router = APIRouter(tags=["rental safety"])


def view(user, rows):
    payload = dict(id=user.id, name=user.display_name, **standing(rows),
                cases=[dict(id=r.id, reason=r.reason, source=r.source, state=r.state,
                            created=r.created, evidence=r.evidence, appeal=r.appeal,
                            resolution=r.resolution) for r in rows])
    payload["email"] = user.email
    payload["role"] = user.role
    payload["title"] = user.display_name
    payload["subtitle"] = user.email
    payload["display"] = {"user": user_card(user)}
    return payload


@router.get("/messages/standing")
async def mine(db: AsyncSession = Depends(get_db), user: User = Depends(require_roles("landlord"))):
    return view(user, await history(db, user.id))


class Note(BaseModel):
    reason: str = Field(min_length=3, max_length=300, pattern=r"\S")


@router.post("/messages/standing/{case_id}/appeal")
async def appeal(case_id: str, body: Note, db: AsyncSession = Depends(get_db),
                 user: User = Depends(require_roles("landlord"))):
    row = await db.get(Case, case_id, with_for_update=True)
    if not row or row.user_id != user.id:
        raise NotFoundError()
    if row.appeal or row.state not in ("confirmed", "ban", "suspend"):
        raise ConflictError("This case cannot be appealed again.")
    row.appeal = body.reason
    row.resolution = None
    await db.flush()
    return view(user, await history(db, user.id))


@router.get("/admin/rental-safety")
async def queue(offset: int = Query(0, ge=0), db: AsyncSession = Depends(get_db),
                admin: User = Depends(require_roles("admin"))):
    from sqlalchemy import case, func, or_, and_
    priority = func.max(case((or_(Case.state == "pending", and_(
        Case.appeal.is_not(None), Case.resolution.is_(None))), 1), else_=0))
    users = list(await db.scalars(select(User).outerjoin(Case, Case.user_id == User.id)
                 .where(User.role == "landlord").group_by(User.id)
                 .order_by(priority.desc(), func.max(Case.created).desc().nullslast(), User.id)
                 .offset(offset).limit(30)))
    rows = list(await db.scalars(select(Case).where(Case.user_id.in_([u.id for u in users]))
                                 .order_by(Case.created.desc())))
    return [view(u, [r for r in rows if r.user_id == u.id]) for u in users]


class Decision(Note):
    action: Literal["confirm", "dismiss", "uphold", "ban", "suspend", "restore"]
    case_id: str | None = None


@router.post("/admin/rental-safety/{uid}")
async def decide(uid: str, body: Decision, db: AsyncSession = Depends(get_db),
                 admin: User = Depends(require_roles("admin"))):
    user = await db.get(User, uid, with_for_update=True)
    if not user or user.role != "landlord":
        raise NotFoundError()
    stamp, action = rental_safety.now(), body.action
    rows = await history(db, uid)
    status = standing(rows)["status"]
    if action in ("ban", "suspend", "restore"):
        if (action == "restore" and status == "active") or (action == "ban" and status == "banned") or (
                action == "suspend" and status != "active"):
            raise ConflictError("Review the current standing first.")
        row = Case(user_id=uid, state=action, created=stamp, decided=stamp, source="admin",
                   reason=body.reason, evidence="")
        db.add(row)
        await db.flush()
    else:
        row = next((c for c in rows if c.id == body.case_id), None)
        if not row:
            raise NotFoundError()
        if action == "confirm" and row.state == "pending" and status == "active":
            row.state, row.decided = "confirmed", stamp
        elif action == "dismiss" and row.state in ("confirmed", "pending", "ban", "suspend"):
            row.state = "dismissed"
        elif action == "uphold" and row.appeal and not row.resolution:
            pass
        else:
            raise ValidationAppError("Decision not available for this case.")
        row.resolution = body.reason
        # Only an actual moderation decision updates the imported report.
        # Ordinary case reads and status edits must not alter rental flags.
        from app.services.dispute_service import mirror_legacy_decision

        await mirror_legacy_decision(db, incident=row, admin=admin, action=action)
    db.add(AuditLog(actor_id=admin.id, action="rental."+action, target=uid, reason=row.id+": "+body.reason))
    await db.flush()
    rows = await history(db, uid)
    db.add(Notification(user_id=uid, title="Rental safety decision: "+action,
                        body=body.reason+" "+summary(standing(rows)), link="/landlord/messages"))
    return view(user, rows)
