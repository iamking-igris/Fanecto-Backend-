"""Disputes and reports centre, including legacy rental safety reports."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError, NotFoundError, ValidationAppError
from app.models.inspection import Inspection
from app.models.messaging import Conversation, Message, RentalIncident
from app.models.ops import Dispute, DisputeEvent
from app.models.payment import Payment, Refund
from app.models.platform import AgentAgreement, AuditLog, Notification, Review
from app.models.property import Property
from app.models.user import User
from app.services.admin_display import user_card
from app.services.admin_moderation import ban_user, suspend_user
from app.services.admin_support import send_admin_message
from app.services.platform_settings import setting
from app.services.realtime import queue_event, queue_badge_refresh

TYPES = {"dispute", "report"}
CATEGORIES = {
    "payment",
    "inspection",
    "property",
    "behaviour",
    "fraud",
    "scam",
    "harassment",
    "listing_inaccurate",
    "other",
}
STATUSES = {"open", "investigating", "awaiting_response", "resolved", "dismissed"}
PRIORITIES = {"low", "normal", "high", "urgent"}
OPEN_STATUSES = {"open", "investigating", "awaiting_response"}
OUTCOMES = {
    "in_favour_of_opener",
    "in_favour_of_against",
    "split",
    "no_action",
    "dismissed",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _loads(raw: str | None, fallback):
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return fallback


def _incident_status(state: str | None) -> str:
    if state == "pending":
        return "open"
    if state == "dismissed":
        return "dismissed"
    return "resolved"


async def sync_legacy_reports(db: AsyncSession) -> None:
    incidents = list((await db.scalars(select(RentalIncident))).all())
    if not incidents:
        return
    existing = {
        row.legacy_id
        for row in (
            await db.scalars(select(Dispute).where(Dispute.legacy_source == "rental_incident"))
        ).all()
        if row.legacy_id
    }
    for incident in incidents:
        if incident.id in existing:
            # Import once. The Disputes Centre owns its case workflow; a
            # read/refresh must not undo investigating, resolved or dismissed
            # statuses. Explicit rental-safety decisions are mirrored below.
            continue
        stamp = incident.created or utcnow()
        dispute = Dispute(
            id=incident.id,
            type="report",
            category="harassment",
            subject=(incident.reason or "Rental safety report")[:200],
            description=incident.evidence or incident.reason or "Legacy rental safety report",
            status=_incident_status(incident.state),
            priority="normal",
            opened_by_id=None,
            against_user_id=incident.user_id,
            evidence_json=json.dumps([incident.evidence] if incident.evidence else []),
            legacy_source="rental_incident",
            legacy_id=incident.id,
            created_at=stamp,
            updated_at=incident.decided or stamp,
            last_activity_at=incident.decided or stamp,
        )
        if dispute.status in {"resolved", "dismissed"}:
            dispute.resolution_json = json.dumps(
                {
                    "outcome": "dismissed" if dispute.status == "dismissed" else "no_action",
                    "summary": incident.resolution or incident.state or "Legacy report",
                    "actions": {},
                }
            )
        db.add(dispute)
        db.add(
            DisputeEvent(
                dispute_id=dispute.id,
                kind="status",
                author_id=None,
                body=f"Imported from rental safety report ({incident.state}).",
                visibility="internal",
                created_at=stamp,
            )
        )
    await db.flush()


async def _users_map(db: AsyncSession, ids: set[str | None]) -> dict[str, User]:
    clean = {uid for uid in ids if uid}
    if not clean:
        return {}
    return {user.id: user for user in (await db.scalars(select(User).where(User.id.in_(clean)))).all()}


def _card(users: dict[str, User], user_id: str | None):
    if not user_id:
        return None
    return user_card(users.get(user_id), user_id)


async def _touch(dispute: Dispute) -> None:
    stamp = utcnow()
    dispute.updated_at = stamp
    dispute.last_activity_at = stamp


async def _event(
    db: AsyncSession,
    dispute: Dispute,
    *,
    kind: str,
    author_id: str | None,
    body: str,
    visibility: str = "parties",
    evidence: list | None = None,
) -> DisputeEvent:
    row = DisputeEvent(
        dispute_id=dispute.id,
        kind=kind,
        author_id=author_id,
        body=body,
        visibility=visibility,
        evidence_json=json.dumps(evidence or []),
        created_at=utcnow(),
    )
    db.add(row)
    await _touch(dispute)
    await db.flush()
    return row


async def mirror_legacy_decision(
    db: AsyncSession, *, incident: RentalIncident, admin: User, action: str
) -> None:
    """Mirror an explicit rental-safety decision, not a report read.

    Case closure in the Disputes Centre does not confirm a strike, dismiss
    a strike, or change account standing. Those remain rental-safety actions.
    """
    dispute = await db.scalar(
        select(Dispute).where(
            Dispute.legacy_source == "rental_incident",
            Dispute.legacy_id == incident.id,
        ).with_for_update()
    )
    if dispute is None:
        # The next import will start with the incident's current decision.
        return
    dispute.status = _incident_status(incident.state)
    summary = incident.resolution or f"Rental safety decision: {action}"
    if dispute.status in {"resolved", "dismissed"}:
        dispute.resolution_json = json.dumps({
            "outcome": "dismissed" if dispute.status == "dismissed" else "no_action",
            "summary": summary,
            "actions": {},
        })
    await _event(db, dispute, kind="status", author_id=admin.id,
                 body=f"Rental safety decision: {action}. {summary}", visibility="internal")


async def _notify(db: AsyncSession, user_id: str | None, *, title: str, body: str, dispute_id: str) -> None:
    if not user_id:
        return
    db.add(
        Notification(
            user_id=user_id,
            title=title,
            body=body,
            kind="dispute",
            link=f"/disputes/{dispute_id}",
        )
    )
    queue_event(db, [user_id], "notification.created", {"kind": "dispute", "id": dispute_id})


async def _notify_admins(db: AsyncSession, *, title: str, body: str, dispute_id: str) -> None:
    admin_ids = list(await db.scalars(select(User.id).where(User.role == "admin", User.account_status == "active")))
    for admin_id in admin_ids:
        db.add(
            Notification(
                user_id=admin_id,
                title=title,
                body=body,
                kind="dispute",
                link=f"/admin/disputes/{dispute_id}",
            )
        )
    if admin_ids:
        queue_badge_refresh(db, admin_ids)


def _party_ids(dispute: Dispute) -> set[str]:
    return {uid for uid in (dispute.opened_by_id, dispute.against_user_id) if uid}


def _require_party(user: User, dispute: Dispute) -> None:
    if user.role == "admin":
        return
    if user.id not in _party_ids(dispute):
        raise ForbiddenError("Only the parties can view this dispute")


async def _signed_evidence(items: list) -> list:
    signed = []
    for item in items or []:
        if not isinstance(item, str) or not item:
            continue
        if item.startswith("http://") or item.startswith("https://"):
            signed.append({"key": None, "url": item})
            continue
        try:
            from app.integrations.storage.purposes import parse_object_key
            from app.api.v1.endpoints.uploads import _access_payload

            parsed = parse_object_key(item)
            payload = await _access_payload(parsed)
            signed.append({"key": item, "url": payload.get("url")})
        except Exception:
            signed.append({"key": item, "url": item})
    return signed


async def _linked(db: AsyncSession, dispute: Dispute) -> dict[str, Any]:
    property_row = await db.get(Property, dispute.property_id) if dispute.property_id else None
    inspection = await db.get(Inspection, dispute.inspection_id) if dispute.inspection_id else None
    payment = await db.get(Payment, dispute.payment_id) if dispute.payment_id else None
    agreement = await db.get(AgentAgreement, dispute.agreement_id) if dispute.agreement_id else None
    review = await db.get(Review, dispute.review_id) if dispute.review_id else None
    message = await db.get(Message, dispute.message_id) if dispute.message_id else None
    inspection_title = None
    if inspection:
        prop = await db.get(Property, inspection.property_id)
        inspection_title = prop.title if prop else inspection.id
    agreement_title = None
    if agreement and agreement.property_id:
        prop = await db.get(Property, agreement.property_id)
        agreement_title = prop.title if prop else agreement.id
    return {
        "property": {"id": property_row.id, "title": property_row.title} if property_row else None,
        "inspection": {"id": inspection.id, "title": inspection_title} if inspection else None,
        "payment": {
            "id": payment.id,
            "title": f"{payment.kind} · {payment.amount}",
            "amount": payment.amount,
            "status": payment.status,
        }
        if payment
        else None,
        "agreement": {"id": agreement.id, "title": agreement_title or agreement.id} if agreement else None,
        "review": {"id": review.id, "title": (review.comment or "Review")[:80]} if review else None,
        "message": {"id": message.id, "title": (message.body or "")[:80]} if message else None,
    }


async def create_dispute(db: AsyncSession, *, user: User, body: dict) -> dict:
    kind = str(body.get("type") or "").strip()
    category = str(body.get("category") or "").strip()
    subject = str(body.get("subject") or "").strip()
    description = str(body.get("description") or "").strip()
    if kind not in TYPES:
        raise ValidationAppError("type must be dispute or report")
    if category not in CATEGORIES:
        raise ValidationAppError("Invalid category")
    if not subject or not description:
        raise ValidationAppError("subject and description are required")
    against_id = body.get("against_user_id")
    if against_id:
        against = await db.get(User, against_id)
        if against is None:
            raise NotFoundError("User not found")
        if against.id == user.id:
            raise ValidationAppError("You cannot open a dispute against yourself")
    evidence = body.get("evidence") or []
    if not isinstance(evidence, list):
        raise ValidationAppError("evidence must be a list")
    payment = await db.get(Payment, body["payment_id"]) if body.get("payment_id") else None
    dispute = Dispute(
        type=kind,
        category=category,
        subject=subject[:200],
        description=description,
        status="open",
        priority="high" if category in {"fraud", "scam", "harassment"} else "normal",
        opened_by_id=user.id,
        against_user_id=against_id,
        property_id=body.get("property_id"),
        inspection_id=body.get("inspection_id"),
        payment_id=body.get("payment_id"),
        agreement_id=body.get("agreement_id"),
        review_id=body.get("review_id"),
        message_id=body.get("message_id"),
        evidence_json=json.dumps(evidence),
        amount_at_stake=payment.amount if payment else None,
        created_at=utcnow(),
        updated_at=utcnow(),
        last_activity_at=utcnow(),
    )
    db.add(dispute)
    await db.flush()
    await _event(db, dispute, kind="message", author_id=user.id, body=description, evidence=evidence)
    if dispute.review_id and kind == "report":
        await _maybe_hide_review(db, dispute.review_id)
    await _notify_admins(db, title="New dispute or report", body=subject, dispute_id=dispute.id)
    if against_id:
        await _notify(db, against_id, title="A dispute was opened", body=subject, dispute_id=dispute.id)
    return await user_detail(db, user=user, dispute_id=dispute.id)


async def _maybe_hide_review(db: AsyncSession, review_id: str) -> None:
    threshold = int(setting("moderation.auto_hide_review_reports_threshold", 3) or 3)
    count = int(
        await db.scalar(
            select(func.count()).where(Dispute.review_id == review_id, Dispute.type == "report")
        )
        or 0
    )
    if count >= threshold:
        review = await db.get(Review, review_id)
        if review and not review.hidden:
            review.hidden = True
            db.add(AuditLog(actor_id=None, action="review.auto_hide", target=review_id, reason=f"{count} reports"))


async def list_mine(db: AsyncSession, *, user: User) -> list[dict]:
    await sync_legacy_reports(db)
    rows = list(
        (
            await db.scalars(
                select(Dispute)
                .where(or_(Dispute.opened_by_id == user.id, Dispute.against_user_id == user.id))
                .order_by(Dispute.last_activity_at.desc())
            )
        ).all()
    )
    users = await _users_map(db, {row.opened_by_id for row in rows} | {row.against_user_id for row in rows})
    return [await _list_item(db, row, users) for row in rows]


async def _list_item(db: AsyncSession, row: Dispute, users: dict[str, User]) -> dict:
    prop = await db.get(Property, row.property_id) if row.property_id else None
    assigned = users.get(row.assigned_to_id) if row.assigned_to_id else None
    if row.assigned_to_id and assigned is None:
        assigned = await db.get(User, row.assigned_to_id)
    return {
        "id": row.id,
        "type": row.type,
        "category": row.category,
        "subject": row.subject,
        "status": row.status,
        "priority": row.priority,
        "opened_by": _card(users, row.opened_by_id),
        "against": _card(users, row.against_user_id),
        "property": {"id": prop.id, "title": prop.title} if prop else None,
        "amount_at_stake": row.amount_at_stake,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "last_activity_at": _iso(row.last_activity_at),
        "assigned_to": {"id": assigned.id, "name": assigned.display_name} if assigned else None,
    }


async def user_detail(db: AsyncSession, *, user: User, dispute_id: str) -> dict:
    await sync_legacy_reports(db)
    dispute = await db.get(Dispute, dispute_id)
    if dispute is None:
        raise NotFoundError("Dispute not found")
    _require_party(user, dispute)
    return await _detail(db, dispute, viewer=user, admin=user.role == "admin")


async def _detail(db: AsyncSession, dispute: Dispute, *, viewer: User, admin: bool) -> dict:
    users = await _users_map(
        db,
        {dispute.opened_by_id, dispute.against_user_id, dispute.assigned_to_id},
    )
    events = list(
        (
            await db.scalars(
                select(DisputeEvent)
                .where(DisputeEvent.dispute_id == dispute.id)
                .order_by(DisputeEvent.created_at.asc(), DisputeEvent.id.asc())
            )
        ).all()
    )
    author_ids = {event.author_id for event in events if event.author_id}
    authors = await _users_map(db, author_ids)
    users.update(authors)
    timeline = []
    for event in events:
        if not admin and event.visibility != "parties":
            continue
        timeline.append(
            {
                "id": event.id,
                "kind": event.kind,
                "author": _card(users, event.author_id),
                "body": event.body,
                "visibility": event.visibility,
                "created_at": _iso(event.created_at),
                "evidence": await _signed_evidence(_loads(event.evidence_json, [])),
            }
        )
    assigned = users.get(dispute.assigned_to_id) if dispute.assigned_to_id else None
    payload = {
        "id": dispute.id,
        "type": dispute.type,
        "category": dispute.category,
        "subject": dispute.subject,
        "description": dispute.description,
        "status": dispute.status,
        "priority": dispute.priority,
        "opened_by": _card(users, dispute.opened_by_id),
        "against": _card(users, dispute.against_user_id),
        "property": None,
        "amount_at_stake": dispute.amount_at_stake,
        "created_at": _iso(dispute.created_at),
        "updated_at": _iso(dispute.updated_at),
        "last_activity_at": _iso(dispute.last_activity_at),
        "assigned_to": {"id": assigned.id, "name": assigned.display_name} if assigned else None,
        "evidence": await _signed_evidence(_loads(dispute.evidence_json, [])),
        "linked": await _linked(db, dispute),
        "timeline": timeline,
        "resolution": _loads(dispute.resolution_json, None),
        "legacy_source": dispute.legacy_source,
        "legacy_id": dispute.legacy_id,
    }
    linked = payload["linked"]
    payload["property"] = linked.get("property")
    payload.update({k: linked.get(k) for k in ("inspection", "payment", "agreement", "review", "message")})
    return payload


async def add_party_message(
    db: AsyncSession, *, user: User, dispute_id: str, body: str, evidence: list | None = None
) -> dict:
    dispute = await db.get(Dispute, dispute_id)
    if dispute is None:
        raise NotFoundError("Dispute not found")
    _require_party(user, dispute)
    text = (body or "").strip()
    if not text:
        raise ValidationAppError("body is required")
    if dispute.status in {"resolved", "dismissed"}:
        raise ValidationAppError("This dispute is closed")
    await _event(db, dispute, kind="message", author_id=user.id, body=text, evidence=evidence or [])
    others = _party_ids(dispute) - {user.id}
    for uid in others:
        await _notify(db, uid, title="New dispute message", body=text[:180], dispute_id=dispute.id)
    if user.role != "admin":
        await _notify_admins(db, title="Dispute reply", body=text[:180], dispute_id=dispute.id)
    return await user_detail(db, user=user, dispute_id=dispute.id)


async def admin_list(
    db: AsyncSession,
    *,
    admin: User,
    status: str = "",
    type: str = "",
    category: str = "",
    priority: str = "",
    q: str = "",
    page: int = 0,
) -> dict:
    if admin.role != "admin":
        raise ForbiddenError("Admin only")
    await sync_legacy_reports(db)
    stmt = select(Dispute)
    if status:
        stmt = stmt.where(Dispute.status == status)
    if type:
        stmt = stmt.where(Dispute.type == type)
    if category:
        stmt = stmt.where(Dispute.category == category)
    if priority:
        stmt = stmt.where(Dispute.priority == priority)
    if q.strip():
        needle = f"%{q.strip()}%"
        user_ids = list(
            await db.scalars(
                select(User.id).where(or_(User.display_name.ilike(needle), User.email.ilike(needle)))
            )
        )
        clauses = [Dispute.subject.ilike(needle), Dispute.description.ilike(needle), Dispute.id.ilike(needle)]
        if user_ids:
            clauses.append(Dispute.opened_by_id.in_(user_ids))
            clauses.append(Dispute.against_user_id.in_(user_ids))
        stmt = stmt.where(or_(*clauses))
    total = int(await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = list(
        (
            await db.scalars(
                stmt.order_by(Dispute.last_activity_at.desc(), Dispute.id).offset(max(page, 0) * 20).limit(20)
            )
        ).all()
    )
    users = await _users_map(
        db,
        {row.opened_by_id for row in rows}
        | {row.against_user_id for row in rows}
        | {row.assigned_to_id for row in rows},
    )
    counts = {}
    for key in ("open", "investigating", "awaiting_response", "resolved", "dismissed"):
        counts[key] = int(await db.scalar(select(func.count()).where(Dispute.status == key)) or 0)
    return {
        "total": total,
        "page": page,
        "items": [await _list_item(db, row, users) for row in rows],
        "counts": counts,
    }


async def admin_detail(db: AsyncSession, *, admin: User, dispute_id: str) -> dict:
    if admin.role != "admin":
        raise ForbiddenError("Admin only")
    await sync_legacy_reports(db)
    dispute = await db.get(Dispute, dispute_id)
    if dispute is None:
        raise NotFoundError("Dispute not found")
    return await _detail(db, dispute, viewer=admin, admin=True)


async def assign(db: AsyncSession, *, admin: User, dispute_id: str, admin_id: str | None) -> dict:
    dispute = await _admin_dispute(db, admin, dispute_id)
    if admin_id:
        target = await db.get(User, admin_id)
        if target is None or target.role != "admin":
            raise ValidationAppError("admin_id must be an administrator")
        dispute.assigned_to_id = target.id
        body = f"Assigned to {target.display_name}"
    else:
        dispute.assigned_to_id = None
        body = "Unassigned"
    await _event(db, dispute, kind="status", author_id=admin.id, body=body, visibility="internal")
    db.add(AuditLog(actor_id=admin.id, action="dispute.assign", target=dispute.id, reason=body))
    return await admin_detail(db, admin=admin, dispute_id=dispute.id)


async def set_status(
    db: AsyncSession,
    *,
    admin: User,
    dispute_id: str,
    status: str,
    priority: str | None = None,
    note: str | None = None,
) -> dict:
    dispute = await _admin_dispute(db, admin, dispute_id)
    if status not in STATUSES:
        raise ValidationAppError("Invalid status")
    if priority is not None and priority not in PRIORITIES:
        raise ValidationAppError("Invalid priority")
    dispute.status = status
    if priority:
        dispute.priority = priority
    body = f"Status set to {status}"
    if priority:
        body += f", priority {priority}"
    if note:
        body += f". {note.strip()}"
    await _event(db, dispute, kind="status", author_id=admin.id, body=body, visibility="parties")
    db.add(AuditLog(actor_id=admin.id, action="dispute.status", target=dispute.id, reason=body[:200]))
    for uid in _party_ids(dispute):
        await _notify(db, uid, title="Dispute updated", body=body, dispute_id=dispute.id)
    return await admin_detail(db, admin=admin, dispute_id=dispute.id)


async def add_note(db: AsyncSession, *, admin: User, dispute_id: str, body: str) -> dict:
    dispute = await _admin_dispute(db, admin, dispute_id)
    text = (body or "").strip()
    if not text:
        raise ValidationAppError("body is required")
    await _event(db, dispute, kind="note", author_id=admin.id, body=text, visibility="internal")
    db.add(AuditLog(actor_id=admin.id, action="dispute.note", target=dispute.id, reason=text[:200]))
    return await admin_detail(db, admin=admin, dispute_id=dispute.id)


async def admin_message(
    db: AsyncSession, *, admin: User, dispute_id: str, body: str, to: str
) -> dict:
    dispute = await _admin_dispute(db, admin, dispute_id)
    text = (body or "").strip()
    if not text:
        raise ValidationAppError("body is required")
    if to not in {"both", "opener", "against"}:
        raise ValidationAppError("to must be both, opener, or against")
    recipients: list[str] = []
    if to in {"both", "opener"} and dispute.opened_by_id:
        recipients.append(dispute.opened_by_id)
    if to in {"both", "against"} and dispute.against_user_id:
        recipients.append(dispute.against_user_id)
    if not recipients:
        raise ValidationAppError("No recipient available")
    for uid in recipients:
        await send_admin_message(db, admin=admin, user_id=uid, body=text, dispute_id=dispute.id)
        await _notify(db, uid, title="Fanecto Support replied", body=text[:180], dispute_id=dispute.id)
    await _event(db, dispute, kind="message", author_id=admin.id, body=text, visibility="parties")
    db.add(AuditLog(actor_id=admin.id, action="dispute.message", target=dispute.id, reason=text[:200]))
    return await admin_detail(db, admin=admin, dispute_id=dispute.id)


async def resolve(db: AsyncSession, *, admin: User, dispute_id: str, body: dict) -> dict:
    dispute = await _admin_dispute(db, admin, dispute_id)
    outcome = str(body.get("outcome") or "").strip()
    summary = str(body.get("summary") or "").strip()
    if outcome not in OUTCOMES:
        raise ValidationAppError("Invalid outcome")
    if not summary:
        raise ValidationAppError("summary is required")
    actions = body.get("actions") or {}
    if not isinstance(actions, dict):
        raise ValidationAppError("actions must be an object")
    applied = await _apply_actions(db, admin=admin, dispute=dispute, actions=actions, summary=summary)
    dispute.status = "dismissed" if outcome == "dismissed" else "resolved"
    dispute.resolution_json = json.dumps({"outcome": outcome, "summary": summary, "actions": applied})
    await _event(
        db,
        dispute,
        kind="resolution",
        author_id=admin.id,
        body=summary,
        visibility="parties",
    )
    db.add(AuditLog(actor_id=admin.id, action="dispute.resolve", target=dispute.id, reason=summary[:200]))
    for uid in _party_ids(dispute):
        await _notify(db, uid, title="Dispute resolved", body=summary, dispute_id=dispute.id)
        try:
            await send_admin_message(db, admin=admin, user_id=uid, body=summary, dispute_id=dispute.id)
        except Exception:
            pass
    return await admin_detail(db, admin=admin, dispute_id=dispute.id)


async def _apply_actions(db: AsyncSession, *, admin: User, dispute: Dispute, actions: dict, summary: str) -> dict:
    applied: dict[str, Any] = {}
    refund_payment_id = actions.get("refund_payment_id")
    if refund_payment_id:
        payment = await db.get(Payment, refund_payment_id)
        if payment is None:
            raise NotFoundError("Payment not found")
        amount = actions.get("refund_amount")
        if amount is None:
            amount = payment.amount
        amount = int(amount)
        if amount <= 0 or amount > payment.amount:
            raise ValidationAppError("refund_amount is invalid")
        refund = Refund(
            payment_id=payment.id,
            inspection_id=payment.inspection_id,
            amount=amount,
            status="processed" if payment.provider == "mock" else "initiated",
            reason=summary[:255],
        )
        db.add(refund)
        if payment.provider == "mock" and amount >= payment.amount:
            payment.status = "refunded"
        elif payment.status == "captured":
            payment.status = "refund_pending"
        db.add(AuditLog(actor_id=admin.id, action="refund.create", target=payment.id, reason=summary[:200]))
        applied["refund_payment_id"] = payment.id
        applied["refund_amount"] = amount
        await db.flush()
        applied["refund_id"] = refund.id
    if actions.get("suspend_user_id"):
        hours = actions.get("suspend_hours")
        await suspend_user(
            db,
            admin=admin,
            user_id=actions["suspend_user_id"],
            reason=summary,
            duration_hours=int(hours) if hours is not None else None,
        )
        applied["suspend_user_id"] = actions["suspend_user_id"]
        applied["suspend_hours"] = hours
    if actions.get("ban_user_id"):
        await ban_user(db, admin=admin, user_id=actions["ban_user_id"], reason=summary)
        applied["ban_user_id"] = actions["ban_user_id"]
    if actions.get("hide_review_id"):
        review = await db.get(Review, actions["hide_review_id"])
        if review is None:
            raise NotFoundError("Review not found")
        review.hidden = True
        db.add(AuditLog(actor_id=admin.id, action="review.hide", target=review.id, reason=summary[:200]))
        applied["hide_review_id"] = review.id
    if actions.get("unpublish_property_id"):
        prop = await db.get(Property, actions["unpublish_property_id"])
        if prop is None:
            raise NotFoundError("Property not found")
        if prop.status == "published":
            prop.status = "unpublished"
        db.add(AuditLog(actor_id=admin.id, action="property.unpublish", target=prop.id, reason=summary[:200]))
        applied["unpublish_property_id"] = prop.id
    return applied


async def _admin_dispute(db: AsyncSession, admin: User, dispute_id: str) -> Dispute:
    if admin.role != "admin":
        raise ForbiddenError("Admin only")
    await sync_legacy_reports(db)
    dispute = await db.get(Dispute, dispute_id)
    if dispute is None:
        raise NotFoundError("Dispute not found")
    return dispute


async def open_dispute_count(db: AsyncSession) -> int:
    await sync_legacy_reports(db)
    return int(await db.scalar(select(func.count()).where(Dispute.status.in_(tuple(OPEN_STATUSES)))) or 0)
