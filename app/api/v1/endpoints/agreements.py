"""Mutual, property-scoped management authorization."""
import json
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from app.database.session import get_db
from app.models.messaging import Conversation, ConversationParticipant
from app.models.platform import AgentAgreement, Notification
from app.models.property import Property
from app.models.user import User
from app.services.agent_listing_policy import can_publish_agent
from app.services.platform_settings import default_commission, validate_commission
from app.services.property_management import (
    DEFAULT_COMMISSION,
    DEFAULT_RESPONSIBILITIES,
    can_propose_for,
    is_handed_over,
    open_agreement,
    public_person,
)

router = APIRouter(prefix="/agreements", tags=["agreements"])


class Terms(BaseModel):
    commission: int = Field(ge=0, le=99, strict=True)
    responsibilities: str = Field(min_length=1, max_length=3000)

    @field_validator("responsibilities")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Enter management responsibilities")
        return value.strip()


class Proposal(BaseModel):
    property_id: str
    agent_id: str | None = None
    landlord_id: str | None = None
    commission: int = Field(default=DEFAULT_COMMISSION, ge=0, le=99, strict=True)
    responsibilities: str = Field(
        default=DEFAULT_RESPONSIBILITIES, min_length=1, max_length=3000
    )
    conversation_id: str | None = Field(default=None, max_length=36)

    @field_validator("responsibilities")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Enter management responsibilities")
        return value.strip()


class Decision(BaseModel):
    action: Literal["accept", "reject", "counter", "end"]
    version: int = Field(ge=1, strict=True)
    terms: Terms | None = None


def require_participant(user, agreement):
    if user.id not in (agreement.landlord_id, agreement.agent_id):
        raise ForbiddenError("Not your agreement")


async def serialize(db, a):
    owner = await db.get(User, a.landlord_id)
    agent = await db.get(User, a.agent_id)
    prop = await db.get(Property, a.property_id) if a.property_id else None
    return dict(
        id=a.id,
        landlord_id=a.landlord_id,
        agent_id=a.agent_id,
        landlord_name=owner.display_name if owner else "Landlord",
        agent_name=agent.display_name if agent else "Agent",
        property_id=a.property_id,
        property_title=prop.title if prop else "Unavailable listing",
        proposer_id=a.proposer_id,
        version=a.version,
        status=a.status,
        commission=a.commission_value,
        responsibilities=a.note or "",
        history=json.loads(a.history_json or "[]"),
        landlord=public_person(owner),
        agent=public_person(agent),
        can_end=a.status in ("pending", "active"),
    )


async def serialize_many(db, rows):
    if not rows:
        return []
    user_ids = {uid for a in rows for uid in (a.landlord_id, a.agent_id) if uid}
    property_ids = {a.property_id for a in rows if a.property_id}
    people = {
        person.id: person
        for person in (await db.scalars(select(User).where(User.id.in_(user_ids)))).all()
    } if user_ids else {}
    properties = {
        prop.id: prop
        for prop in (await db.scalars(select(Property).where(Property.id.in_(property_ids)))).all()
    } if property_ids else {}
    result = []
    for a in rows:
        owner = people.get(a.landlord_id)
        agent = people.get(a.agent_id)
        prop = properties.get(a.property_id) if a.property_id else None
        result.append(
            dict(
                id=a.id,
                landlord_id=a.landlord_id,
                agent_id=a.agent_id,
                landlord_name=owner.display_name if owner else "Landlord",
                agent_name=agent.display_name if agent else "Agent",
                property_id=a.property_id,
                property_title=prop.title if prop else "Unavailable listing",
                proposer_id=a.proposer_id,
                version=a.version,
                status=a.status,
                commission=a.commission_value,
                responsibilities=a.note or "",
                history=json.loads(a.history_json or "[]"),
                landlord=public_person(owner),
                agent=public_person(agent),
                can_end=a.status in ("pending", "active"),
            )
        )
    return result


def record(db, a, user, action):
    history = json.loads(a.history_json or "[]")
    history.append(
        dict(
            actor=user.display_name,
            action=action,
            version=a.version,
            commission=a.commission_value,
            responsibilities=a.note,
            at=datetime.now(timezone.utc).isoformat(),
        )
    )
    a.history_json = json.dumps(history)
    other = a.agent_id if user.id == a.landlord_id else a.landlord_id
    role = "agent" if other == a.agent_id else "landlord"
    db.add(
        Notification(
            user_id=other,
            title=f"Agent agreement: {action}",
            body=f"{user.display_name} updated your property agreement.",
            kind="agreement",
            link=f"/{role}/agreements/{a.id}",
        )
    )


async def open_agreement_chat(db: AsyncSession, user: User, peer_id: str) -> dict:
    if user.role not in ("landlord", "agent") or user.account_status != "active":
        raise ForbiddenError("Only landlords and agents can open a management chat")
    peer = await db.get(User, peer_id, with_for_update=True)
    if not peer or peer.account_status != "active" or peer.id == user.id:
        raise NotFoundError("Contact unavailable")
    if user.role == "landlord" and peer.role != "agent":
        raise NotFoundError("Agent unavailable")
    if user.role == "agent" and peer.role != "landlord":
        raise NotFoundError("Landlord unavailable")
    from app.services.trust import require_identity
    await require_identity(db, user)
    await require_identity(db, peer)
    participants = select(ConversationParticipant.conversation_id).where(
        ConversationParticipant.user_id == user.id
    )
    other = select(ConversationParticipant.conversation_id).where(
        ConversationParticipant.user_id == peer.id
    )
    existing = await db.scalar(
        select(Conversation.id)
        .where(
            Conversation.context == "agreement",
            Conversation.id.in_(participants),
            Conversation.id.in_(other),
        )
        .limit(1)
    )
    if existing:
        return {"id": existing}
    conv = Conversation(context="agreement", restricted=False)
    db.add(conv)
    await db.flush()
    db.add_all(
        [
            ConversationParticipant(conversation_id=conv.id, user_id=uid)
            for uid in (user.id, peer.id)
        ]
    )
    return {"id": conv.id}


async def _eligible_agents(db: AsyncSession) -> list[dict]:
    people = await db.scalars(
        select(User)
        .where(User.role == "agent", User.account_status == "active")
        .order_by(User.display_name, User.id)
    )
    return [
        {**(public_person(person) or {}), "eligible": can_publish_agent(person)}
        for person in people
    ]


async def _landlord_open_properties(db: AsyncSession, landlord_id: str) -> list[dict]:
    props = await db.scalars(
        select(Property)
        .where(
            Property.owner_user_id == landlord_id,
            Property.deleted_at.is_(None),
            Property.status != "deleted",
        )
        .order_by(Property.created_at.desc())
    )
    rows = []
    for prop in props:
        agreement = await open_agreement(db, prop.id)
        rows.append(
            {
                "id": prop.id,
                "title": prop.title,
                "status": prop.status,
                "area": prop.area,
                "city": prop.city,
                "state": prop.state,
                "agent_user_id": prop.agent_user_id,
                "agent_managed": is_handed_over(prop),
                "can_propose_agreement": can_propose_for(
                    prop,
                    await db.get(User, landlord_id),
                    agreement,
                ),
                "landlord_id": landlord_id,
                "management": None
                if agreement is None
                else {
                    "id": agreement.id,
                    "status": agreement.status,
                    "agent_id": agreement.agent_id,
                    "commission": agreement.commission_value,
                },
            }
        )
    return rows


async def _agent_proposable_properties(
    db: AsyncSession, agent: User, *, landlord_id: str | None = None
) -> list[dict]:
    query = (
        select(Property)
        .where(
            Property.deleted_at.is_(None),
            Property.status != "deleted",
            Property.owner_user_id != agent.id,
        )
        .order_by(Property.created_at.desc())
    )
    if landlord_id:
        query = query.where(Property.owner_user_id == landlord_id)
    props = list(await db.scalars(query))
    owner_ids = {prop.owner_user_id for prop in props}
    owners = {
        person.id: person
        for person in (
            await db.scalars(select(User).where(User.id.in_(owner_ids)))
        ).all()
    } if owner_ids else {}
    rows = []
    for prop in props:
        owner = owners.get(prop.owner_user_id)
        if not owner or owner.role != "landlord" or owner.account_status != "active":
            continue
        agreement = await open_agreement(db, prop.id)
        rows.append(
            {
                "id": prop.id,
                "title": prop.title,
                "status": prop.status,
                "area": prop.area,
                "city": prop.city,
                "state": prop.state,
                "agent_user_id": prop.agent_user_id,
                "agent_managed": is_handed_over(prop),
                "landlord_id": owner.id,
                "can_propose_agreement": can_propose_for(prop, agent, agreement),
                "management": None
                if agreement is None
                else {
                    "id": agreement.id,
                    "status": agreement.status,
                    "agent_id": agreement.agent_id,
                    "commission": agreement.commission_value,
                },
            }
        )
    return rows


async def _eligible_landlords(db: AsyncSession, properties: list[dict]) -> list[dict]:
    landlord_ids = []
    seen = set()
    for row in properties:
        landlord_id = row.get("landlord_id")
        if landlord_id and landlord_id not in seen and row.get("can_propose_agreement"):
            landlord_ids.append(landlord_id)
            seen.add(landlord_id)
    if not landlord_ids:
        return []
    people = {
        person.id: person
        for person in (await db.scalars(select(User).where(User.id.in_(landlord_ids)))).all()
    }
    result = []
    for landlord_id in landlord_ids:
        person = people.get(landlord_id)
        if person:
            result.append({**(public_person(person) or {}), "eligible": True})
    return result


@router.get("")
async def agreements(
    response: Response,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "private, no-store"
    if user.role not in ("landlord", "agent", "admin"):
        raise ForbiddenError("Not a property provider")
    q = select(AgentAgreement).where(AgentAgreement.property_id.is_not(None))
    if user.role != "admin":
        q = q.where(or_(AgentAgreement.landlord_id == user.id, AgentAgreement.agent_id == user.id))
    rows = list(await db.scalars(q.order_by(AgentAgreement.created_at.desc())))
    return await serialize_many(db, rows)


@router.get("/defaults")
async def proposal_defaults(user: User = Depends(get_current_user)):
    if user.role not in ("landlord", "agent", "admin"):
        raise ForbiddenError("Not a property provider")
    return {
        "commission": default_commission(),
        "responsibilities": DEFAULT_RESPONSIBILITIES,
    }


@router.get("/proposal-options")
async def proposal_options(
    response: Response,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    property_id: str | None = Query(default=None),
    agent_id: str | None = Query(default=None),
    landlord_id: str | None = Query(default=None),
    conversation_id: str | None = Query(default=None),
):
    """Prefill a landlord or agent proposal from a listing, profile, or chat."""
    response.headers["Cache-Control"] = "private, no-store"
    if user.role not in ("landlord", "agent") or user.account_status != "active":
        raise ForbiddenError("Only landlords and agents can propose a management agreement")
    inferred_agent_id = agent_id
    inferred_property_id = property_id
    inferred_landlord_id = landlord_id
    if user.role == "agent":
        inferred_agent_id = user.id
    if conversation_id:
        conv = await db.get(Conversation, conversation_id)
        if conv is None:
            raise NotFoundError("Conversation not found")
        member = await db.scalar(
            select(ConversationParticipant.id).where(
                ConversationParticipant.conversation_id == conversation_id,
                ConversationParticipant.user_id == user.id,
            )
        )
        if member is None:
            raise ForbiddenError("Not a participant in this conversation")
        peer_id = await db.scalar(
            select(ConversationParticipant.user_id).where(
                ConversationParticipant.conversation_id == conversation_id,
                ConversationParticipant.user_id != user.id,
            )
        )
        peer = await db.get(User, peer_id) if peer_id else None
        if conv.context == "agreement" and peer and peer.role == "agent" and user.role == "landlord":
            inferred_agent_id = inferred_agent_id or peer.id
        if conv.context == "agreement" and peer and peer.role == "landlord" and user.role == "agent":
            inferred_landlord_id = inferred_landlord_id or peer.id
        if conv.property_id:
            inferred_property_id = inferred_property_id or conv.property_id
    prop = None
    agreement = None
    if inferred_property_id:
        prop = await db.get(Property, inferred_property_id)
        if user.role == "landlord":
            if not prop or prop.owner_user_id != user.id or prop.deleted_at or prop.status == "deleted":
                raise NotFoundError("Listing unavailable")
        else:
            owner = await db.get(User, prop.owner_user_id) if prop else None
            if (
                not prop
                or prop.deleted_at
                or prop.status == "deleted"
                or not owner
                or owner.role != "landlord"
                or owner.account_status != "active"
            ):
                raise NotFoundError("Listing unavailable")
            inferred_landlord_id = inferred_landlord_id or owner.id
        agreement = await open_agreement(db, prop.id)
    if user.role == "landlord":
        agent = await db.get(User, inferred_agent_id) if inferred_agent_id else None
        if inferred_agent_id and (agent is None or agent.role != "agent"):
            raise NotFoundError("Agent unavailable")
        properties = await _landlord_open_properties(db, user.id)
        agents = await _eligible_agents(db)
        landlords: list[dict] = []
        landlord = None
    else:
        if not can_publish_agent(user):
            raise ForbiddenError("Agent is not eligible to manage listings")
        agent = user
        landlord = await db.get(User, inferred_landlord_id) if inferred_landlord_id else None
        if inferred_landlord_id and (
            landlord is None or landlord.role != "landlord" or landlord.account_status != "active"
        ):
            raise NotFoundError("Landlord unavailable")
        properties = await _agent_proposable_properties(
            db, user, landlord_id=inferred_landlord_id
        )
        agents = [{**(public_person(user) or {}), "eligible": True}]
        landlords = await _eligible_landlords(db, properties)
    # Opening the modal without a preselected listing/agent must not freeze
    # can_propose at false: the current landlord UI loads options once, then
    # lets the landlord pick from `properties` and `agents`.
    selected_property_ok = prop is None or can_propose_for(prop, user, agreement)
    selected_agent_ok = agent is None or can_publish_agent(agent)
    has_property_choice = any(row["can_propose_agreement"] for row in properties)
    has_agent_choice = any(row.get("eligible") for row in agents)
    has_landlord_choice = user.role == "landlord" or any(row.get("eligible") for row in landlords)
    if prop and agent:
        can_propose = bool(selected_property_ok and selected_agent_ok)
    elif prop:
        can_propose = bool(selected_property_ok and has_agent_choice)
    elif agent and user.role == "landlord":
        can_propose = bool(selected_agent_ok and has_property_choice)
    else:
        can_propose = bool(has_property_choice and has_agent_choice and has_landlord_choice)
    return {
        "property_id": prop.id if prop else inferred_property_id,
        "agent_id": agent.id if agent else inferred_agent_id,
        "landlord_id": (
            user.id if user.role == "landlord" else (landlord.id if landlord else inferred_landlord_id)
        ),
        "conversation_id": conversation_id,
        "defaults": {
            "commission": default_commission(),
            "responsibilities": DEFAULT_RESPONSIBILITIES,
        },
        "property": None
        if prop is None
        else {
            "id": prop.id,
            "title": prop.title,
            "status": prop.status,
            "agent_managed": is_handed_over(prop),
            "can_propose_agreement": can_propose_for(prop, user, agreement),
        },
        "agent": None
        if agent is None
        else {**(public_person(agent) or {}), "eligible": can_publish_agent(agent)},
        "landlord": None if landlord is None else public_person(landlord),
        "agreement": None
        if agreement is None
        else {
            "id": agreement.id,
            "status": agreement.status,
            "commission": agreement.commission_value,
            "agent_id": agreement.agent_id,
        },
        "can_propose": can_propose,
        "properties": properties,
        "agents": agents,
        "landlords": landlords,
    }


@router.post("/chat/{peer_id}")
async def chat(
    peer_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await open_agreement_chat(db, user, peer_id)


@router.post("", status_code=201)
async def propose(
    body: Proposal,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if user.role not in ("landlord", "agent") or user.account_status != "active":
        raise ForbiddenError("Only landlords and agents can propose a management agreement")
    from app.services.trust import require_identity
    await require_identity(db, user)
    prop = await db.get(Property, body.property_id, with_for_update=True)
    if user.role == "landlord":
        if not body.agent_id:
            raise ValidationAppError("agent_id is required")
        agent = await db.get(User, body.agent_id)
        landlord = user
        if not prop or prop.owner_user_id != user.id or prop.deleted_at or prop.status == "deleted":
            raise NotFoundError("Listing unavailable")
    else:
        if not can_publish_agent(user):
            raise ForbiddenError("Agent is not eligible to manage listings")
        if body.agent_id and body.agent_id != user.id:
            raise ForbiddenError("Agents can only propose themselves")
        agent = user
        if not prop or prop.deleted_at or prop.status == "deleted":
            raise NotFoundError("Listing unavailable")
        landlord = await db.get(User, prop.owner_user_id)
        if (
            not landlord
            or landlord.role != "landlord"
            or landlord.account_status != "active"
            or landlord.id == user.id
        ):
            raise NotFoundError("Listing unavailable")
        if body.landlord_id and body.landlord_id != landlord.id:
            raise ForbiddenError("landlord_id does not match this listing")
    if not agent or not can_publish_agent(agent):
        raise ForbiddenError("Agent is not eligible to manage listings")
    await require_identity(db, agent)
    await require_identity(db, landlord)
    if body.conversation_id:
        conv = await db.get(Conversation, body.conversation_id)
        if conv is None or conv.context != "agreement":
            raise ValidationAppError("conversation_id must be an agreement chat")
        members = set(
            await db.scalars(
                select(ConversationParticipant.user_id).where(
                    ConversationParticipant.conversation_id == conv.id
                )
            )
        )
        if members != {landlord.id, agent.id}:
            raise ForbiddenError("Conversation does not match this landlord and agent")
    validate_commission(body.commission)
    if prop.agent_user_id or await db.scalar(
        select(AgentAgreement.id).where(
            AgentAgreement.property_id == prop.id, AgentAgreement.status == "pending"
        )
    ):
        raise ConflictError("End the existing agreement or proposal first")
    a = AgentAgreement(
        landlord_id=landlord.id,
        agent_id=agent.id,
        property_id=prop.id,
        proposer_id=user.id,
        status="pending",
        version=1,
        commission_value=body.commission,
        note=body.responsibilities.strip(),
    )
    db.add(a)
    await db.flush()
    record(db, a, user, "proposed")
    from app.services.realtime import queue_event

    queue_event(
        db,
        [a.landlord_id, a.agent_id],
        "agreement.updated",
        {"id": a.id, "status": a.status, "property_id": a.property_id, "version": a.version},
    )
    payload = await serialize(db, a)
    if body.conversation_id:
        payload["conversation_id"] = body.conversation_id
    return payload


@router.get("/{agreement_id}")
async def get_agreement(
    agreement_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    a = await db.get(AgentAgreement, agreement_id)
    if not a or not a.property_id:
        raise NotFoundError("Agreement not found")
    if user.role != "admin":
        require_participant(user, a)
    return await serialize(db, a)


@router.post("/{agreement_id}/decision")
async def decide(
    agreement_id: str,
    body: Decision,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    a = await db.get(AgentAgreement, agreement_id, with_for_update=True)
    if not a or not a.property_id:
        raise NotFoundError("Agreement not found")
    if not (user.role == "admin" and body.action == "end"):
        require_participant(user, a)
    if a.version != body.version:
        raise ConflictError("The terms changed. Refresh and review them.")
    prop = await db.get(Property, a.property_id, with_for_update=True)
    if body.action in {"accept", "counter"}:
        from app.services.trust import require_identity
        await require_identity(db, user)
    if body.action == "end":
        if a.status not in ("pending", "active"):
            raise ConflictError("Agreement already closed")
        if a.status == "active" and prop and prop.agent_user_id == a.agent_id:
            prop.agent_user_id = None
            from app.models.trust import TrustReview
            from sqlalchemy import update
            await db.execute(update(TrustReview).where(TrustReview.user_id == a.agent_id, TrustReview.role == "agent", TrustReview.scope == prop.id).values(status="revoked", reason="Management agreement ended"))
        a.status = "ended"
    elif a.status != "pending" or a.proposer_id == user.id:
        raise ConflictError("Only the recipient may respond to the current proposal")
    elif body.action == "reject":
        a.status = "rejected"
    elif body.action == "counter":
        if not body.terms:
            raise ConflictError("Provide revised terms")
        validate_commission(body.terms.commission)
        a.commission_value = body.terms.commission
        a.note = body.terms.responsibilities.strip()
        a.proposer_id = user.id
    elif body.action == "accept":
        agent = await db.get(User, a.agent_id)
        owner = await db.get(User, a.landlord_id)
        if (
            not prop
            or prop.deleted_at
            or prop.status == "deleted"
            or prop.agent_user_id
            or prop.owner_user_id != a.landlord_id
            or not agent
            or not can_publish_agent(agent)
            or not owner
            or owner.account_status != "active"
        ):
            raise ConflictError("Listing or agent is no longer eligible")
        await require_identity(db, agent)
        await require_identity(db, owner)
        from app.services.trust import approved
        if not await approved(db, owner, prop.id):
            raise ForbiddenError("The landlord must verify this property before management can begin.")
        prop.agent_user_id = a.agent_id
        # Owner authority remains valid; the accepted agreement authorises
        # the identity-verified agent. Do not unpublish an approved listing.
        a.status = "active"
    a.version += 1
    record(db, a, user, body.action)
    await db.flush()
    from app.services.realtime import queue_event

    queue_event(
        db,
        [a.landlord_id, a.agent_id],
        "agreement.updated",
        {"id": a.id, "status": a.status, "property_id": a.property_id, "version": a.version},
    )
    return await serialize(db, a)
