"""Mutual, property-scoped management authorization."""
import json
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.database.session import get_db
from app.models.platform import AgentAgreement, Notification
from app.models.property import Property
from app.models.user import User
from app.models.messaging import Conversation, ConversationParticipant
from app.services.agent_listing_policy import can_publish_agent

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


class Proposal(Terms):
    property_id: str
    agent_id: str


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
    return dict(id=a.id, landlord_id=a.landlord_id, agent_id=a.agent_id,
                landlord_name=owner.display_name if owner else "Landlord",
                agent_name=agent.display_name if agent else "Agent",
                property_id=a.property_id, property_title=prop.title if prop else "Unavailable listing",
                proposer_id=a.proposer_id, version=a.version, status=a.status,
                commission=a.commission_value, responsibilities=a.note or "",
                history=json.loads(a.history_json or "[]"))


def record(db, a, user, action):
    history = json.loads(a.history_json or "[]")
    history.append(dict(actor=user.display_name, action=action, version=a.version,
                        commission=a.commission_value, responsibilities=a.note,
                        at=datetime.now(timezone.utc).isoformat()))
    a.history_json = json.dumps(history)
    other = a.agent_id if user.id == a.landlord_id else a.landlord_id
    role = "agent" if other == a.agent_id else "landlord"
    db.add(Notification(user_id=other, title=f"Agent agreement: {action}",
                        body=f"{user.display_name} updated your property agreement.",
                        kind="agreement", link=f"/{role}/agreements/{a.id}"))


@router.get("")
async def agreements(response: Response, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    if user.role not in ("landlord", "agent", "admin"):
        raise ForbiddenError("Not a property provider")
    q = select(AgentAgreement).where(AgentAgreement.property_id.is_not(None))
    if user.role != "admin":
        q = q.where(or_(AgentAgreement.landlord_id == user.id, AgentAgreement.agent_id == user.id))
    rows = await db.scalars(q.order_by(AgentAgreement.created_at.desc()))
    return [await serialize(db, a) for a in rows]


@router.post("/chat/{agent_id}")
async def chat(agent_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    if user.role != "landlord" or user.account_status != "active":
        raise ForbiddenError("Only landlords can contact agents")
    agent = await db.get(User, agent_id, with_for_update=True)
    if not agent or agent.role != "agent" or agent.account_status != "active":
        raise NotFoundError("Agent unavailable")
    participants = select(ConversationParticipant.conversation_id).where(ConversationParticipant.user_id == user.id)
    peer = select(ConversationParticipant.conversation_id).where(ConversationParticipant.user_id == agent.id)
    existing = await db.scalar(select(Conversation.id).where(Conversation.context == "agreement",
        Conversation.id.in_(participants), Conversation.id.in_(peer)).limit(1))
    if existing:
        return {"id": existing}
    conv = Conversation(context="agreement", restricted=False)
    db.add(conv)
    await db.flush()
    db.add_all([ConversationParticipant(conversation_id=conv.id, user_id=uid) for uid in (user.id, agent.id)])
    return {"id": conv.id}


@router.post("", status_code=201)
async def propose(body: Proposal, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    if user.role != "landlord" or user.account_status != "active":
        raise ForbiddenError("Only the landlord can assign their listing")
    prop = await db.get(Property, body.property_id, with_for_update=True)
    agent = await db.get(User, body.agent_id)
    if not prop or prop.owner_user_id != user.id or prop.deleted_at or prop.status == "deleted":
        raise NotFoundError("Listing unavailable")
    if not agent or not can_publish_agent(agent):
        raise ForbiddenError("Agent is not eligible to manage listings")
    if prop.agent_user_id or await db.scalar(select(AgentAgreement.id).where(
        AgentAgreement.property_id == prop.id, AgentAgreement.status == "pending"
    )):
        raise ConflictError("End the existing agreement or proposal first")
    a = AgentAgreement(landlord_id=user.id, agent_id=agent.id, property_id=prop.id,
                       proposer_id=user.id, status="pending", version=1,
                       commission_value=body.commission, note=body.responsibilities.strip())
    db.add(a)
    await db.flush()
    record(db, a, user, "proposed")
    return await serialize(db, a)


@router.post("/{agreement_id}/decision")
async def decide(agreement_id: str, body: Decision, db: AsyncSession = Depends(get_db),
                 user: User = Depends(get_current_user)):
    a = await db.get(AgentAgreement, agreement_id, with_for_update=True)
    if not a or not a.property_id:
        raise NotFoundError("Agreement not found")
    require_participant(user, a)
    if a.version != body.version:
        raise ConflictError("The terms changed. Refresh and review them.")
    prop = await db.get(Property, a.property_id, with_for_update=True)
    if body.action == "end":
        if a.status not in ("pending", "active"):
            raise ConflictError("Agreement already closed")
        if a.status == "active" and prop and prop.agent_user_id == a.agent_id:
            prop.agent_user_id = None
        a.status = "ended"
    elif a.status != "pending" or a.proposer_id == user.id:
        raise ConflictError("Only the recipient may respond to the current proposal")
    elif body.action == "reject":
        a.status = "rejected"
    elif body.action == "counter":
        if not body.terms:
            raise ConflictError("Provide revised terms")
        a.commission_value = body.terms.commission
        a.note = body.terms.responsibilities.strip()
        a.proposer_id = user.id
    elif body.action == "accept":
        agent = await db.get(User, a.agent_id)
        owner = await db.get(User, a.landlord_id)
        if (not prop or prop.deleted_at or prop.status == "deleted" or prop.agent_user_id
                or prop.owner_user_id != a.landlord_id or not agent or not can_publish_agent(agent)
                or not owner or owner.account_status != "active"):
            raise ConflictError("Listing or agent is no longer eligible")
        prop.agent_user_id = a.agent_id
        a.status = "active"
    a.version += 1
    record(db, a, user, body.action)
    await db.flush()
    return await serialize(db, a)
