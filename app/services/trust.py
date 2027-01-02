"""Authoritative trust gates shared by marketplace entry points."""
from datetime import datetime, timezone

from sqlalchemy import select, or_, and_, update
from sqlalchemy.orm import aliased
from app.core.exceptions import ForbiddenError, NotFoundError
from app.models.trust import TrustReview
from app.models.user import User
from app.models.property import Property
from app.models.messaging import Conversation, ConversationParticipant
from app.models.platform import AgentAgreement, AuditLog, Notification, RentPaymentRequest
from app.models.inspection import Inspection

PROVIDERS = {"landlord", "agent"}
DOCUMENT_REVIEW_ROLES = PROVIDERS | {"inspector"}
DOCUMENT_EXEMPT_ROLES = {"student", "seeker"}
# Keep known historical roles for legacy submission/admin override guards.
ROLES = DOCUMENT_REVIEW_ROLES | DOCUMENT_EXEMPT_ROLES


def active_review_clause():
    """Reviews actionable under the current policy, including role changes."""
    return and_(TrustReview.role.in_(DOCUMENT_REVIEW_ROLES),
                select(User.id).where(User.id == TrustReview.user_id,
                    User.role == TrustReview.role).correlate(TrustReview).exists(),
                or_(TrustReview.scope == "identity", select(Property.id).where(
                    Property.id == TrustReview.scope, Property.owner_user_id == TrustReview.user_id,
                    Property.deleted_at.is_(None)).correlate(TrustReview).exists()))


async def review_for(db, user, scope="identity"):
    return await db.scalar(select(TrustReview).where(
        TrustReview.user_id == user.id, TrustReview.role == user.role, TrustReview.scope == scope))


async def approved(db, user, scope="identity"):
    if not user or user.role not in ROLES or user.account_status != "active":
        return False
    review = await review_for(db, user, scope)
    if not review or review.status != "approved":
        return False
    if scope == "identity":
        return user.verification_status == "verified" and (
            user.role != "inspector" or (review.training_confirmed and user.inspector_activated))
    return await approved(db, user)


async def require_identity(db, user):
    # An exemption is not a verified identity or a change to account standing.
    if user and user.role in DOCUMENT_EXEMPT_ROLES:
        if user.account_status != "active":
            raise ForbiddenError("This account is restricted. Contact Help & Support.")
        return
    if not user or (user.role != "admin" and not await approved(db, user)):
        raise ForbiddenError("Complete verification in Settings → Trust & verification before continuing.")


async def require_property(db, property_id):
    prop = await db.get(Property, property_id)
    if not prop or prop.deleted_at:
        raise NotFoundError("Property unavailable")
    owner = await db.get(User, prop.owner_user_id) if prop.owner_user_id else None
    if not owner or owner.role not in PROVIDERS or not await approved(db, owner, prop.id):
        raise ForbiddenError("The property owner must complete identity and property authority approval.")
    if prop.agent_user_id and prop.agent_user_id != prop.owner_user_id:
        agent = await db.get(User, prop.agent_user_id)
        agreement = await db.scalar(select(AgentAgreement.id).where(
            AgentAgreement.property_id == prop.id, AgentAgreement.landlord_id == prop.owner_user_id,
            AgentAgreement.agent_id == prop.agent_user_id, AgentAgreement.status == "active").limit(1))
        if not agreement or not agent or agent.role != "agent" or not await approved(db, agent):
            raise ForbiddenError("The managing agent needs approved identity and an active management agreement.")
    return prop


async def pause_properties(db, user_id, scope="identity"):
    conditions = [Property.status == "published", or_(Property.owner_user_id == user_id, Property.agent_user_id == user_id)]
    if scope != "identity":
        conditions.extend([Property.id == scope, Property.owner_user_id == user_id])
    await db.execute(update(Property).where(*conditions).values(status="unpublished"))


async def guard_conversation(db, user, conversation_id):
    """Existing paid cases and support remain usable during a verification hold."""
    if user.role == "admin":
        return
    conv = await db.get(Conversation, conversation_id)
    if not conv or conv.context == "support":
        return
    if conv.inspection_id:
        job = await db.get(Inspection, conv.inspection_id)
        if job and job.paid_at:
            return
    paid = await db.scalar(select(RentPaymentRequest.id).where(
        RentPaymentRequest.conversation_id == conversation_id,
        RentPaymentRequest.status == "paid").limit(1))
    if paid:
        return
    if user.role in PROVIDERS | {"inspector"}:
        await require_identity(db, user)
    if conv.property_id and conv.context in {"rental", "inspection"}:
        await require_property(db, conv.property_id)
    # An old negotiation thread must not let a pending agent/landlord participate.
    peers = (await db.scalars(select(User).join(ConversationParticipant,
        ConversationParticipant.user_id == User.id).where(
        ConversationParticipant.conversation_id == conversation_id))).all()
    for peer in peers:
        if peer.role in PROVIDERS | {"inspector"}:
            await require_identity(db, peer)


def public_property_clause():
    """Fail closed in catalog even if status is stale or a provider is suspended."""
    def eligible(column, *, owner):
        user, identity = aliased(User), aliased(TrustReview)
        query = select(user.id).join(identity, and_(
            identity.user_id == user.id, identity.role == user.role,
            identity.scope == "identity", identity.status == "approved"))
        if owner:
            authority = aliased(TrustReview)
            query = query.join(authority, and_(authority.user_id == user.id,
                authority.role == user.role, authority.scope == Property.id,
                authority.status == "approved"))
        return query.where(user.id == column, user.role.in_(PROVIDERS if owner else {"agent"}),
            user.account_status == "active", user.verification_status == "verified"
        ).correlate(Property).exists()
    agreement = select(AgentAgreement.id).where(
        AgentAgreement.property_id == Property.id, AgentAgreement.landlord_id == Property.owner_user_id,
        AgentAgreement.agent_id == Property.agent_user_id, AgentAgreement.status == "active"
    ).correlate(Property).exists()
    return and_(Property.owner_user_id.is_not(None), eligible(Property.owner_user_id, owner=True),
                or_(Property.agent_user_id.is_(None), Property.agent_user_id == Property.owner_user_id,
                    and_(eligible(Property.agent_user_id, owner=False), agreement)))


async def publish_first_approved_drafts(db, *, user, scope, admin_id):
    """Publish once, when the last required trust review is approved.

    Never reopen a manually unpublished, rented, deleted or previously live
    listing. Use the same eligibility predicate as the public catalog.
    """
    if user.role not in PROVIDERS:
        return
    await db.flush()  # make the new review decision visible to the eligibility query
    conditions = [
        Property.status == "draft",
        Property.published_at.is_(None),
        Property.deleted_at.is_(None),
        Property.available_units > 0,
        Property.verification_status.in_(("verified", "unverified")),
        or_(Property.owner_user_id == user.id, Property.agent_user_id == user.id),
    ]
    if scope != "identity":
        conditions.append(Property.id == scope)
    candidates = (await db.scalars(
        select(Property).where(*conditions).order_by(Property.id).with_for_update()
        .execution_options(populate_existing=True)
    )).all()
    from app.services.realtime import queue_event

    for prop in candidates:
        # Check all current providers after locking the draft, including an
        # assigned agent. This also handles reviews arriving in either order.
        eligible = await db.scalar(select(Property.id).where(
            Property.id == prop.id, public_property_clause()))
        if not eligible:
            continue
        prop.status = "published"
        prop.published_at = datetime.now(timezone.utc)
        db.add(AuditLog(actor_id=admin_id, action="property.auto_publish", target=prop.id))
        audience = {uid for uid in (prop.owner_user_id, prop.agent_user_id) if uid}
        for uid in audience:
            db.add(Notification(user_id=uid, title="Your listing is live",
                                body="Your required checks have been approved and your listing is now visible to students.",
                                kind="verification", link=f"/properties/{prop.id}"))
        queue_event(db, audience, "property.updated", {
            "id": prop.id, "status": prop.status, "action": "published",
        })


async def paid_tenant(db, user, property_id):
    if not user:
        return False
    return bool(await db.scalar(select(RentPaymentRequest.id).where(
        RentPaymentRequest.property_id == property_id,
        RentPaymentRequest.to_user_id == user.id,
        RentPaymentRequest.status == "paid").limit(1)))
