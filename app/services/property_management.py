"""Agent-management visibility, inquiry routing, and public listing cards."""
from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.storage.factory import stored_object_url
from app.integrations.storage.purposes import InvalidObjectKey, parse_object_key
from app.models.platform import AgentAgreement
from app.models.property import Property
from app.models.user import User
from app.services.agent_listing_policy import can_publish_agent

DEFAULT_COMMISSION = 10
DEFAULT_RESPONSIBILITIES = "Manage tenant enquiries, viewings, and listing updates."
OPEN_AGREEMENT_STATUSES = ("pending", "active")
LEAD_PROPERTY_STATUSES = ("draft", "published", "unpublished")


def is_handed_over(prop: Property) -> bool:
    """True when a landlord listing has a distinct assigned managing agent."""
    return bool(prop.agent_user_id and prop.agent_user_id != prop.owner_user_id)


def _avatar_url(user_id: str, key: str | None) -> str | None:
    if not key:
        return None
    try:
        parsed = parse_object_key(key)
    except InvalidObjectKey:
        return None
    if parsed.owner_id != user_id or parsed.purpose != "avatar":
        return None
    return stored_object_url(parsed.key)


def public_person(person: User | None) -> dict | None:
    if person is None:
        return None
    return {
        "id": person.id,
        "role": person.role,
        "display_name": person.display_name,
        "avatar_url": _avatar_url(person.id, person.avatar_object_key),
        "identity_verified": person.verification_status == "verified",
        "fanecto_verified": bool(person.fanecto_verified),
    }


def agreement_summary(agreement: AgentAgreement | None) -> dict | None:
    if agreement is None:
        return None
    return {
        "id": agreement.id,
        "status": agreement.status,
        "commission": agreement.commission_value,
        "responsibilities": agreement.note or "",
        "landlord_id": agreement.landlord_id,
        "agent_id": agreement.agent_id,
        "property_id": agreement.property_id,
        "version": agreement.version,
        "proposer_id": agreement.proposer_id,
    }


async def active_agreement(
    db: AsyncSession, property_id: str, *, agent_id: str | None = None
) -> AgentAgreement | None:
    q = select(AgentAgreement).where(
        AgentAgreement.property_id == property_id,
        AgentAgreement.status == "active",
    )
    if agent_id:
        q = q.where(AgentAgreement.agent_id == agent_id)
    return await db.scalar(q.order_by(AgentAgreement.created_at.desc()).limit(1))


async def open_agreement(db: AsyncSession, property_id: str) -> AgentAgreement | None:
    return await db.scalar(
        select(AgentAgreement)
        .where(
            AgentAgreement.property_id == property_id,
            AgentAgreement.status.in_(OPEN_AGREEMENT_STATUSES),
        )
        .order_by(AgentAgreement.created_at.desc())
        .limit(1)
    )


async def managed_property_ids(db: AsyncSession, agent_id: str) -> list[str]:
    rows = await db.scalars(
        select(AgentAgreement.property_id).where(
            AgentAgreement.agent_id == agent_id,
            AgentAgreement.status == "active",
            AgentAgreement.property_id.is_not(None),
        )
    )
    return [pid for pid in rows.all() if pid]


async def agreements_by_property(
    db: AsyncSession, property_ids: list[str]
) -> dict[str, AgentAgreement]:
    if not property_ids:
        return {}
    rows = await db.scalars(
        select(AgentAgreement)
        .where(
            AgentAgreement.property_id.in_(property_ids),
            AgentAgreement.status.in_(OPEN_AGREEMENT_STATUSES),
        )
        .order_by(AgentAgreement.created_at.desc())
    )
    found: dict[str, AgentAgreement] = {}
    for row in rows:
        if row.property_id and row.property_id not in found:
            found[row.property_id] = row
        elif row.property_id and row.status == "active":
            found[row.property_id] = row
    return found


async def users_by_id(db: AsyncSession, user_ids: set[str]) -> dict[str, User]:
    ids = [uid for uid in user_ids if uid]
    if not ids:
        return {}
    rows = await db.scalars(select(User).where(User.id.in_(ids)))
    return {row.id: row for row in rows}


def inquiry_recipient_from_cache(
    prop: Property,
    *,
    people: dict[str, User] | None = None,
    agreement: AgentAgreement | None = None,
) -> tuple[str, str] | None:
    """Return the inquiry recipient when the needed rows are already loaded."""
    lookup = people or {}
    if is_handed_over(prop):
        manager = lookup.get(prop.agent_user_id) if prop.agent_user_id else None
        active = agreement if agreement and agreement.status == "active" else None
        if (
            active
            and manager
            and active.agent_id == prop.agent_user_id
            and can_publish_agent(manager)
        ):
            return manager.id, "agent"
        if manager is None and prop.agent_user_id:
            return None
    owner = lookup.get(prop.owner_user_id)
    if owner is None:
        return None
    if owner.role == "agent":
        return prop.owner_user_id, "agent"
    return prop.owner_user_id, "landlord"


async def inquiry_recipient(db: AsyncSession, prop: Property) -> tuple[str, str]:
    """Who receives a new rental inquiry, and whether that person is the agent.

    Handed-over listings route to the managing agent when the agreement is
    active and the agent can publish. Agent-owned listings route to the agent
    who posted them. Every other listing routes to the landlord.
    """
    if is_handed_over(prop):
        manager = await db.get(User, prop.agent_user_id)
        agreement = await active_agreement(db, prop.id, agent_id=prop.agent_user_id)
        if agreement and manager and can_publish_agent(manager):
            return manager.id, "agent"
    owner = await db.get(User, prop.owner_user_id)
    if owner and owner.role == "agent":
        return prop.owner_user_id, "agent"
    return prop.owner_user_id, "landlord"


def listing_kind(prop: Property, viewer: User | None) -> str:
    if viewer is None:
        return "managed" if is_handed_over(prop) else "listed"
    if prop.owner_user_id == viewer.id:
        return "owned"
    if prop.agent_user_id == viewer.id:
        return "managed" if is_handed_over(prop) else "owned"
    return "managed" if is_handed_over(prop) else "listed"


def can_propose_for(prop: Property, viewer: User | None, agreement: AgentAgreement | None) -> bool:
    if viewer is None or viewer.account_status != "active":
        return False
    if prop.deleted_at is not None or prop.status == "deleted":
        return False
    if is_handed_over(prop):
        return False
    if agreement and agreement.status in OPEN_AGREEMENT_STATUSES:
        return False
    if viewer.role == "landlord" and viewer.id == prop.owner_user_id:
        return True
    if viewer.role == "agent" and viewer.id != prop.owner_user_id:
        return True
    return False


async def management_fields(
    db: AsyncSession,
    prop: Property,
    *,
    viewer: User | None = None,
    agreement: AgentAgreement | None = None,
    people: dict[str, User] | None = None,
) -> dict:
    """Additive listing fields for public cards and the caller's inventory."""
    if agreement is None:
        agreement = await open_agreement(db, prop.id)
    active = agreement if agreement and agreement.status == "active" else None
    handed_over = bool(active and is_handed_over(prop) and prop.agent_user_id == active.agent_id)
    lookup = people or {}
    agent = lookup.get(prop.agent_user_id) if prop.agent_user_id else None
    owner = lookup.get(prop.owner_user_id)
    if agent is None and prop.agent_user_id:
        agent = await db.get(User, prop.agent_user_id)
    if owner is None:
        owner = await db.get(User, prop.owner_user_id)
    cached = inquiry_recipient_from_cache(prop, people=lookup, agreement=agreement)
    recipient_id, recipient_role = cached if cached else await inquiry_recipient(db, prop)
    recipient = lookup.get(recipient_id) or await db.get(User, recipient_id)
    managing_agent = public_person(agent) if (handed_over or (agent and agent.role == "agent")) else None
    payload = {
        "agent_managed": handed_over,
        "managing_agent": managing_agent if handed_over else (
            public_person(agent) if agent and agent.role == "agent" and prop.owner_user_id == agent.id else None
        ),
        "inquiry_recipient": recipient_role,
        "inquiry_user_id": recipient_id,
        "inquiry_contact": public_person(recipient),
        "listing_kind": listing_kind(prop, viewer),
        "can_propose_agreement": can_propose_for(prop, viewer, agreement),
        "management": None,
        "landlord": public_person(owner) if owner and owner.role == "landlord" else public_person(owner),
    }
    if viewer and viewer.id in {prop.owner_user_id, prop.agent_user_id}:
        payload["management"] = agreement_summary(agreement)
        if payload["management"] and owner:
            payload["management"]["landlord"] = public_person(owner)
        if payload["management"] and agent:
            payload["management"]["agent"] = public_person(agent)
    elif handed_over:
        payload["management"] = {
            "id": active.id if active else None,
            "status": "active",
            "agent_id": prop.agent_user_id,
        }
    return payload


def mine_filter(user: User, managed_ids: list[str]):
    clauses = [
        Property.owner_user_id == user.id,
        Property.agent_user_id == user.id,
    ]
    if managed_ids:
        clauses.append(Property.id.in_(managed_ids))
    return or_(*clauses)
