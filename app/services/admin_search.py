"""Admin global search across people, listings, money, and operations."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inspection import Inspection
from app.models.messaging import Conversation, ConversationParticipant
from app.models.ops import Dispute
from app.models.payment import Payment
from app.models.platform import AgentAgreement, SupportTicket
from app.models.property import Property
from app.models.user import User
from app.services.admin_display import naira, role_label, short_name, user_name
from app.services.dispute_service import sync_legacy_reports

GROUP_ORDER = (
    ("user", "People"),
    ("property", "Listings"),
    ("payment", "Payments"),
    ("inspection", "Inspections"),
    ("support", "Support tickets"),
    ("dispute", "Disputes & reports"),
    ("agreement", "Agreements"),
    ("conversation", "Conversations"),
)


def _like(column, needle: str):
    return cast(column, String).ilike(f"%{needle}%")


def _rank(query: str, *exact: str | None, haystacks: list[str | None]) -> int:
    q = query.strip().lower()
    for value in exact:
        if value and value.lower() == q:
            return 0
    for value in haystacks:
        if value and value.lower() == q:
            return 1
    for value in haystacks:
        if value and value.lower().startswith(q):
            return 2
    return 3


def _iso_day(value: datetime | None) -> str:
    if value is None:
        return ""
    try:
        return value.strftime("%-d %b %Y")
    except ValueError:
        return value.strftime("%d %b %Y").lstrip("0")


async def search(db: AsyncSession, *, q: str, limit: int = 5) -> dict:
    needle = (q or "").strip()
    if len(needle) < 2:
        from app.core.exceptions import ValidationAppError

        raise ValidationAppError("Search query must be at least 2 characters")
    limit = max(1, min(int(limit or 5), 20))
    await sync_legacy_reports(db)
    groups = []
    total = 0
    builders = {
        "user": _users,
        "property": _properties,
        "payment": _payments,
        "inspection": _inspections,
        "support": _support,
        "dispute": _disputes,
        "agreement": _agreements,
        "conversation": _conversations,
    }
    for kind, label in GROUP_ORDER:
        items = await builders[kind](db, needle, limit)
        if not items:
            continue
        groups.append({"type": kind, "label": label, "items": items})
        total += len(items)
    return {"q": needle, "total": total, "groups": groups}


async def _users(db: AsyncSession, needle: str, limit: int) -> list[dict]:
    rows = list(
        (
            await db.scalars(
                select(User)
                .where(
                    or_(
                        _like(User.display_name, needle),
                        _like(User.email, needle),
                        _like(User.phone, needle),
                        _like(User.id, needle),
                        _like(User.first_name, needle),
                        _like(User.last_name, needle),
                    )
                )
                .limit(limit * 4)
            )
        ).all()
    )
    ranked = sorted(
        rows,
        key=lambda user: (
            _rank(needle, user.id, user.email, haystacks=[user.display_name, user.phone, user.email]),
            user.display_name or "",
        ),
    )[:limit]
    items = []
    for user in ranked:
        status = (user.account_status or "active").replace("_", " ").title()
        items.append(
            {
                "id": user.id,
                "title": user_name(user),
                "subtitle": f"{user.email} · {role_label(user.role)}",
                "badge": status,
                "href": f"/admin/users/{user.id}",
            }
        )
    return items


async def _properties(db: AsyncSession, needle: str, limit: int) -> list[dict]:
    rows = list(
        (
            await db.scalars(
                select(Property)
                .where(
                    or_(
                        _like(Property.title, needle),
                        _like(Property.area, needle),
                        _like(Property.address_line, needle),
                        _like(Property.formatted_address, needle),
                        _like(Property.id, needle),
                    )
                )
                .limit(limit * 4)
            )
        ).all()
    )
    owner_ids = {row.owner_user_id for row in rows if row.owner_user_id}
    owners = {}
    if owner_ids:
        owners = {user.id: user for user in (await db.scalars(select(User).where(User.id.in_(owner_ids)))).all()}
    ranked = sorted(
        rows,
        key=lambda prop: (_rank(needle, prop.id, haystacks=[prop.title, prop.area, prop.address_line]), prop.title),
    )[:limit]
    items = []
    for prop in ranked:
        owner = owners.get(prop.owner_user_id) if prop.owner_user_id else None
        owner_bit = f" · Owner {short_name(owner)}" if owner else ""
        items.append(
            {
                "id": prop.id,
                "title": prop.title,
                "subtitle": f"{prop.area} · {(prop.status or '').title()}{owner_bit}",
                "href": f"/admin/properties?id={prop.id}",
            }
        )
    return items


async def _payments(db: AsyncSession, needle: str, limit: int) -> list[dict]:
    payer_ids = list(
        await db.scalars(
            select(User.id).where(or_(_like(User.display_name, needle), _like(User.email, needle)))
        )
    )
    clauses = [
        _like(Payment.id, needle),
        _like(Payment.provider_reference, needle),
        _like(Payment.idempotency_key, needle),
    ]
    if payer_ids:
        clauses.append(Payment.payer_id.in_(payer_ids))
    rows = list((await db.scalars(select(Payment).where(or_(*clauses)).limit(limit * 4))).all())
    payers = {}
    ids = {row.payer_id for row in rows if row.payer_id}
    if ids:
        payers = {user.id: user for user in (await db.scalars(select(User).where(User.id.in_(ids)))).all()}
    ranked = sorted(
        rows,
        key=lambda payment: (
            _rank(
                needle,
                payment.id,
                payment.provider_reference,
                haystacks=[
                    payment.provider_reference,
                    payers[payment.payer_id].display_name if payment.payer_id in payers else None,
                    payers[payment.payer_id].email if payment.payer_id in payers else None,
                ],
            ),
            payment.created_at or datetime.min,
        ),
    )[:limit]
    items = []
    for payment in ranked:
        payer = payers.get(payment.payer_id) if payment.payer_id else None
        who = short_name(payer, "a payer")
        kind = "rent" if payment.kind == "rental" else payment.kind
        items.append(
            {
                "id": payment.id,
                "title": f"{naira(payment.amount)} {kind} from {who}",
                "subtitle": f"{(payment.status or '').replace('_', ' ').title()} · {_iso_day(payment.created_at)}".strip(" ·"),
                "href": f"/admin/payments?id={payment.id}",
            }
        )
    return items


async def _inspections(db: AsyncSession, needle: str, limit: int) -> list[dict]:
    property_ids = list(await db.scalars(select(Property.id).where(_like(Property.title, needle))))
    clauses = [_like(Inspection.id, needle)]
    if property_ids:
        clauses.append(Inspection.property_id.in_(property_ids))
    rows = list((await db.scalars(select(Inspection).where(or_(*clauses)).limit(limit * 4))).all())
    props = {}
    ids = {row.property_id for row in rows if row.property_id}
    if ids:
        props = {prop.id: prop for prop in (await db.scalars(select(Property).where(Property.id.in_(ids)))).all()}
    ranked = sorted(
        rows,
        key=lambda job: (
            _rank(needle, job.id, haystacks=[props[job.property_id].title if job.property_id in props else None]),
            job.created_at or datetime.min,
        ),
    )[:limit]
    items = []
    for job in ranked:
        title = props[job.property_id].title if job.property_id in props else "Inspection"
        items.append(
            {
                "id": job.id,
                "title": title,
                "subtitle": f"{(job.status or '').replace('_', ' ').title()} · {job.id[:8]}",
                "href": f"/admin/inspections?id={job.id}",
            }
        )
    return items


async def _support(db: AsyncSession, needle: str, limit: int) -> list[dict]:
    user_ids = list(
        await db.scalars(
            select(User.id).where(or_(_like(User.display_name, needle), _like(User.email, needle)))
        )
    )
    clauses = [
        _like(SupportTicket.subject, needle),
        _like(SupportTicket.description, needle),
        _like(SupportTicket.id, needle),
    ]
    if user_ids:
        clauses.append(SupportTicket.user_id.in_(user_ids))
    rows = list((await db.scalars(select(SupportTicket).where(or_(*clauses)).limit(limit * 4))).all())
    owners = {}
    ids = {row.user_id for row in rows if row.user_id}
    if ids:
        owners = {user.id: user for user in (await db.scalars(select(User).where(User.id.in_(ids)))).all()}
    ranked = sorted(
        rows,
        key=lambda ticket: (
            _rank(
                needle,
                ticket.id,
                haystacks=[
                    ticket.subject,
                    ticket.description,
                    owners[ticket.user_id].display_name if ticket.user_id in owners else None,
                ],
            ),
            ticket.created_at or datetime.min,
        ),
    )[:limit]
    items = []
    for ticket in ranked:
        owner = owners.get(ticket.user_id) if ticket.user_id else None
        items.append(
            {
                "id": ticket.id,
                "title": ticket.subject,
                "subtitle": f"{user_name(owner, 'Unknown')} · {(ticket.status or '').title()}",
                "href": f"/admin/support?ticket={ticket.id}",
            }
        )
    return items


async def _disputes(db: AsyncSession, needle: str, limit: int) -> list[dict]:
    user_ids = list(
        await db.scalars(
            select(User.id).where(or_(_like(User.display_name, needle), _like(User.email, needle)))
        )
    )
    clauses = [_like(Dispute.subject, needle), _like(Dispute.description, needle), _like(Dispute.id, needle)]
    if user_ids:
        clauses.append(Dispute.opened_by_id.in_(user_ids))
        clauses.append(Dispute.against_user_id.in_(user_ids))
    rows = list((await db.scalars(select(Dispute).where(or_(*clauses)).limit(limit * 4))).all())
    ranked = sorted(
        rows,
        key=lambda row: (_rank(needle, row.id, haystacks=[row.subject, row.description]), row.created_at or datetime.min),
    )[:limit]
    items = []
    for row in ranked:
        items.append(
            {
                "id": row.id,
                "title": row.subject,
                "subtitle": f"{(row.type or '').title()} · {(row.status or '').replace('_', ' ').title()}",
                "href": f"/admin/disputes/{row.id}",
            }
        )
    return items


async def _agreements(db: AsyncSession, needle: str, limit: int) -> list[dict]:
    user_ids = list(await db.scalars(select(User.id).where(_like(User.display_name, needle))))
    property_ids = list(await db.scalars(select(Property.id).where(_like(Property.title, needle))))
    clauses = [_like(AgentAgreement.id, needle)]
    if user_ids:
        clauses.append(AgentAgreement.landlord_id.in_(user_ids))
        clauses.append(AgentAgreement.agent_id.in_(user_ids))
    if property_ids:
        clauses.append(AgentAgreement.property_id.in_(property_ids))
    if len(clauses) == 1 and not user_ids and not property_ids:
        # still search id
        pass
    rows = list((await db.scalars(select(AgentAgreement).where(or_(*clauses)).limit(limit * 4))).all())
    users = {}
    props = {}
    uids = {row.landlord_id for row in rows if row.landlord_id} | {row.agent_id for row in rows if row.agent_id}
    pids = {row.property_id for row in rows if row.property_id}
    if uids:
        users = {user.id: user for user in (await db.scalars(select(User).where(User.id.in_(uids)))).all()}
    if pids:
        props = {prop.id: prop for prop in (await db.scalars(select(Property).where(Property.id.in_(pids)))).all()}
    ranked = sorted(rows, key=lambda row: _rank(needle, row.id, haystacks=[
        users[row.landlord_id].display_name if row.landlord_id in users else None,
        users[row.agent_id].display_name if row.agent_id in users else None,
        props[row.property_id].title if row.property_id in props else None,
    ]))[:limit]
    items = []
    for row in ranked:
        title = props[row.property_id].title if row.property_id in props else "Agreement"
        landlord = short_name(users.get(row.landlord_id), "Landlord")
        agent = short_name(users.get(row.agent_id), "Agent")
        items.append(
            {
                "id": row.id,
                "title": title,
                "subtitle": f"{landlord} · {agent} · {(row.status or '').title()}",
                "href": f"/admin/agreements?id={row.id}",
            }
        )
    return items


async def _conversations(db: AsyncSession, needle: str, limit: int) -> list[dict]:
    user_ids = list(
        await db.scalars(
            select(User.id).where(or_(_like(User.display_name, needle), _like(User.email, needle)))
        )
    )
    if not user_ids:
        rows = list((await db.scalars(select(Conversation).where(_like(Conversation.id, needle)).limit(limit))).all())
    else:
        conv_ids = list(
            await db.scalars(
                select(ConversationParticipant.conversation_id).where(ConversationParticipant.user_id.in_(user_ids))
            )
        )
        clauses = [_like(Conversation.id, needle)]
        if conv_ids:
            clauses.append(Conversation.id.in_(conv_ids))
        rows = list((await db.scalars(select(Conversation).where(or_(*clauses)).limit(limit * 4))).all())
    items = []
    for conv in rows[:limit]:
        participant_ids = list(
            await db.scalars(
                select(ConversationParticipant.user_id).where(ConversationParticipant.conversation_id == conv.id)
            )
        )
        people = []
        if participant_ids:
            people = [
                user_name(user)
                for user in (await db.scalars(select(User).where(User.id.in_(participant_ids)))).all()
                if user.role != "admin"
            ]
        items.append(
            {
                "id": conv.id,
                "title": ", ".join(people) or "Conversation",
                "subtitle": (conv.context or "chat").replace("_", " ").title(),
                "href": f"/admin/communications?id={conv.id}",
            }
        )
    return items
