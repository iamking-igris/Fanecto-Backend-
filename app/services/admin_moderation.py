"""Admin user profiles, moderation, hard delete, and admin accounts."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from app.core.security import hash_password
from app.models.inspection import (
    Inspection,
    InspectionAccessAuthorization,
    InspectionQuote,
    InspectionReport,
)
from app.models.messaging import (
    ChatPresence,
    Conversation,
    ConversationParticipant,
    ConversationPin,
    Message,
    MessageLike,
    RentalIncident,
)
from app.models.payment import LedgerEntry, Payment, PayoutAccount
from app.models.platform import AgentAgreement, AuditLog, Notification, RentPaymentRequest, Review, SupportTicket
from app.models.property import Property, PropertyCreateIdempotency, PropertyImage, SavedProperty
from app.models.roommate import RoommateConnection, RoommateListing
from app.models.user import OAuthAccount, SessionToken, User
from app.schemas.agent_availability import stored_service_areas
from app.services.admin_support import find_support_conversation
from app.services.realtime import queue_event

ALLOWED_STATUSES = {"active", "suspended", "restricted", "banned"}
ALLOWED_ROLES = {"student", "seeker", "landlord", "agent", "inspector", "admin"}
ALLOWED_VERIFICATION = {"unverified", "pending", "verified", "rejected"}
DELETED_LABEL = "Deleted user"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _require_admin(admin: User) -> None:
    if admin.role != "admin":
        raise ForbiddenError("Admin only")


def _iso(value) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def admin_user_object(user: User) -> dict:
    from app.integrations.storage.factory import stored_object_url

    avatar = stored_object_url(user.avatar_object_key) if user.avatar_object_key else None
    areas = stored_service_areas(user)
    return {
        "id": user.id,
        "name": user.display_name,
        "email": user.email,
        "phone": user.phone,
        "role": user.role,
        "avatar_url": avatar,
        "account_status": user.account_status,
        "verification_status": user.verification_status,
        "fanecto_verified": bool(user.fanecto_verified),
        "service_areas": areas,
        "created_at": _iso(user.created_at),
        "last_seen_at": None,
        "suspended_until": _iso(user.suspended_until),
        "status_reason": user.status_reason,
        "display_name": user.display_name,
    }


async def _admin_count(db: AsyncSession) -> int:
    return int(await db.scalar(select(func.count()).where(User.role == "admin")) or 0)


async def _load_target(db: AsyncSession, user_id: str) -> User:
    target = await db.get(User, user_id, with_for_update=True)
    if target is None:
        raise NotFoundError("User not found")
    return target


async def revoke_sessions(db: AsyncSession, user_id: str) -> int:
    stamp = utcnow()
    result = await db.execute(
        update(SessionToken)
        .where(SessionToken.user_id == user_id, SessionToken.revoked_at.is_(None))
        .values(revoked_at=stamp)
    )
    return int(result.rowcount or 0)


def _guard_self(admin: User, target: User, action: str) -> None:
    if admin.id == target.id:
        raise ForbiddenError(f"You cannot {action} your own account")


async def _guard_last_admin(db: AsyncSession, target: User, *, demoting: bool) -> None:
    if target.role != "admin" or not demoting:
        return
    if await _admin_count(db) <= 1:
        raise ForbiddenError("Cannot remove the last remaining admin")


async def _broadcast_user(db: AsyncSession, user_id: str, event: str, payload: dict) -> None:
    queue_event(db, [user_id], event, payload)


async def user_profile(db: AsyncSession, *, admin: User, user_id: str) -> dict:
    _require_admin(admin)
    target = await db.get(User, user_id)
    if target is None:
        raise NotFoundError("User not found")
    presence = await db.get(ChatPresence, user_id)
    user_payload = admin_user_object(target)
    user_payload["last_seen_at"] = _iso(presence.last_seen_at) if presence else None

    listings = list(
        (
            await db.scalars(
                select(Property)
                .where(or_(Property.owner_user_id == user_id, Property.agent_user_id == user_id))
                .order_by(Property.created_at.desc())
                .limit(50)
            )
        ).all()
    )
    inspections = list(
        (
            await db.scalars(
                select(Inspection)
                .where(or_(Inspection.seeker_id == user_id, Inspection.inspector_id == user_id))
                .order_by(Inspection.created_at.desc())
                .limit(50)
            )
        ).all()
    )
    property_ids = {job.property_id for job in inspections}
    property_ids.update(prop.id for prop in listings)
    properties = {}
    if property_ids:
        properties = {
            prop.id: prop
            for prop in (await db.scalars(select(Property).where(Property.id.in_(property_ids)))).all()
        }
    payments = list(
        (
            await db.scalars(
                select(Payment)
                .where(
                    or_(
                        Payment.payer_id == user_id,
                        Payment.rental_owner_id == user_id,
                        Payment.rental_agent_id == user_id,
                    )
                )
                .order_by(Payment.created_at.desc())
                .limit(50)
            )
        ).all()
    )
    reviews = list(
        (
            await db.scalars(
                select(Review).where(Review.target_user_id == user_id).order_by(Review.created_at.desc()).limit(50)
            )
        ).all()
    )
    author_ids = {row.author_id for row in reviews if row.author_id}
    authors = {}
    if author_ids:
        authors = {person.id: person for person in (await db.scalars(select(User).where(User.id.in_(author_ids)))).all()}
    tickets = list(
        (
            await db.scalars(
                select(SupportTicket).where(SupportTicket.user_id == user_id).order_by(SupportTicket.created_at.desc()).limit(50)
            )
        ).all()
    )
    audits = list(
        (
            await db.scalars(
                select(AuditLog)
                .where(or_(AuditLog.target == user_id, AuditLog.actor_id == user_id))
                .order_by(AuditLog.created_at.desc())
                .limit(50)
            )
        ).all()
    )
    actor_ids = {row.actor_id for row in audits if row.actor_id}
    actors = {}
    if actor_ids:
        actors = {person.id: person for person in (await db.scalars(select(User).where(User.id.in_(actor_ids)))).all()}

    amount_paid = int(
        await db.scalar(
            select(func.coalesce(func.sum(Payment.amount), 0)).where(
                Payment.payer_id == user_id,
                Payment.status.in_(["captured", "settlement_pending", "settled", "refund_pending", "refunded"]),
            )
        )
        or 0
    )
    earnings = int(
        await db.scalar(
            select(func.coalesce(func.sum(Payment.amount - Payment.fanecto_fee), 0)).where(
                or_(Payment.rental_owner_id == user_id, Payment.rental_agent_id == user_id),
                Payment.status.in_(["captured", "settlement_pending", "settled"]),
            )
        )
        or 0
    )
    ratings = [row.rating for row in reviews if row.rating]
    conv = await find_support_conversation(db, user_id)
    reports_against = int(
        await db.scalar(select(func.count()).where(RentalIncident.user_id == user_id)) or 0
    )

    return {
        "user": user_payload,
        "stats": {
            "listings": len(listings),
            "inspections": len(inspections),
            "payments_made": int(
                await db.scalar(select(func.count()).where(Payment.payer_id == user_id)) or 0
            ),
            "amount_paid": amount_paid,
            "earnings": earnings,
            "reviews_received": len(reviews),
            "avg_rating": round(sum(ratings) / len(ratings), 1) if ratings else 0,
            "reports_against": reports_against,
            "support_tickets": len(tickets),
        },
        "listings": [
            {"id": prop.id, "title": prop.title, "status": prop.status, "created_at": _iso(prop.created_at)}
            for prop in listings
        ],
        "inspections": [
            {
                "id": job.id,
                "property_title": properties[job.property_id].title if job.property_id in properties else None,
                "status": job.status,
                "scheduled_at": _iso(job.scheduled_at),
            }
            for job in inspections
        ],
        "payments": [
            {
                "id": payment.id,
                "amount": payment.amount,
                "kind": payment.kind,
                "status": payment.status,
                "created_at": _iso(payment.created_at),
            }
            for payment in payments
        ],
        "reviews": [
            {
                "id": row.id,
                "rating": row.rating,
                "comment": row.comment,
                "author": {
                    "id": row.author_id,
                    "name": authors[row.author_id].display_name if row.author_id in authors else DELETED_LABEL,
                },
                "hidden": bool(row.hidden),
                "created_at": _iso(row.created_at),
            }
            for row in reviews
        ],
        "support_tickets": [
            {
                "id": ticket.id,
                "subject": ticket.subject,
                "category": ticket.category,
                "status": ticket.status,
                "created_at": _iso(ticket.created_at),
                "conversation_id": ticket.conversation_id,
            }
            for ticket in tickets
        ],
        "audit": [
            {
                "id": row.id,
                "action": row.action,
                "actor": {
                    "id": row.actor_id,
                    "name": actors[row.actor_id].display_name if row.actor_id in actors else DELETED_LABEL,
                },
                "reason": row.reason,
                "created_at": _iso(row.created_at),
            }
            for row in audits
        ],
        "admin_conversation_id": conv.id if conv else None,
    }


async def patch_user(db: AsyncSession, *, admin: User, user_id: str, updates: dict) -> dict:
    _require_admin(admin)
    target = await _load_target(db, user_id)
    if not updates:
        raise ValidationAppError("No changes submitted")
    if "role" in updates:
        role = str(updates["role"]).strip().lower()
        if role not in ALLOWED_ROLES:
            raise ValidationAppError("Invalid role")
        if target.role == "admin" and role != "admin":
            _guard_self(admin, target, "demote")
            await _guard_last_admin(db, target, demoting=True)
        if target.role != role:
            from app.services.trust import pause_properties
            from app.models.trust import TrustReview
            from sqlalchemy import update
            await pause_properties(db, target.id)
            await db.execute(update(TrustReview).where(TrustReview.user_id == target.id).values(status="revoked", reason="Account role changed"))
            target.verification_status = "unverified"
            target.inspector_activated = False
        target.role = role
    if "display_name" in updates:
        name = str(updates["display_name"] or "").strip()
        if not name:
            raise ValidationAppError("display_name cannot be empty")
        target.display_name = name
    if "account_status" in updates:
        status = str(updates["account_status"]).strip().lower()
        if status not in ALLOWED_STATUSES:
            raise ValidationAppError("Invalid account_status")
        if status in {"suspended", "banned", "restricted"}:
            _guard_self(admin, target, status)
        if target.role == "admin" and status != "active":
            await _guard_last_admin(db, target, demoting=True)
        target.account_status = status
        if status == "active":
            target.suspended_until = None
            target.status_reason = None
        if status in {"suspended", "banned"}:
            await revoke_sessions(db, target.id)
    if "verification_status" in updates:
        verification = str(updates["verification_status"]).strip().lower()
        if verification not in ALLOWED_VERIFICATION:
            raise ValidationAppError("Invalid verification_status")
        from app.services.trust import ROLES
        if target.role in ROLES and verification != target.verification_status:
            raise ForbiddenError("Use the Trust & verification review queue to change verification.")
        target.verification_status = verification
    if "fanecto_verified" in updates:
        target.fanecto_verified = bool(updates["fanecto_verified"])
    db.add(AuditLog(actor_id=admin.id, action="user.update", target=target.id, reason=",".join(sorted(updates))))
    await db.flush()
    await _broadcast_user(db, target.id, "user.updated", {"id": target.id, "account_status": target.account_status})
    return admin_user_object(target)


async def suspend_user(
    db: AsyncSession, *, admin: User, user_id: str, reason: str, duration_hours: int | None
) -> dict:
    _require_admin(admin)
    reason = (reason or "").strip()
    if not reason:
        raise ValidationAppError("reason is required")
    target = await _load_target(db, user_id)
    _guard_self(admin, target, "suspend")
    if target.role == "admin":
        await _guard_last_admin(db, target, demoting=True)
        raise ForbiddenError("Administrator accounts cannot be suspended here")
    target.account_status = "suspended"
    target.status_reason = reason
    target.suspended_until = utcnow() + timedelta(hours=duration_hours) if duration_hours else None
    await revoke_sessions(db, target.id)
    db.add(AuditLog(actor_id=admin.id, action="user.suspend", target=target.id, reason=reason))
    db.add(Notification(user_id=target.id, title="Account suspended", body=reason, kind="moderation"))
    await db.flush()
    await _broadcast_user(db, target.id, "user.updated", {"id": target.id, "account_status": "suspended"})
    return admin_user_object(target)


async def ban_user(db: AsyncSession, *, admin: User, user_id: str, reason: str) -> dict:
    _require_admin(admin)
    reason = (reason or "").strip()
    if not reason:
        raise ValidationAppError("reason is required")
    target = await _load_target(db, user_id)
    _guard_self(admin, target, "ban")
    if target.role == "admin":
        await _guard_last_admin(db, target, demoting=True)
        raise ForbiddenError("Administrator accounts cannot be banned here")
    target.account_status = "banned"
    target.status_reason = reason
    target.suspended_until = None
    await revoke_sessions(db, target.id)
    db.add(AuditLog(actor_id=admin.id, action="user.ban", target=target.id, reason=reason))
    db.add(Notification(user_id=target.id, title="Account banned", body=reason, kind="moderation"))
    await db.flush()
    await _broadcast_user(db, target.id, "user.updated", {"id": target.id, "account_status": "banned"})
    return admin_user_object(target)


async def restore_user(db: AsyncSession, *, admin: User, user_id: str, reason: str | None) -> dict:
    _require_admin(admin)
    target = await _load_target(db, user_id)
    target.account_status = "active"
    target.suspended_until = None
    target.status_reason = None
    db.add(AuditLog(actor_id=admin.id, action="user.restore", target=target.id, reason=(reason or "").strip() or None))
    db.add(Notification(user_id=target.id, title="Account restored", body=reason or "Your account is active again.", kind="moderation"))
    await db.flush()
    await _broadcast_user(db, target.id, "user.updated", {"id": target.id, "account_status": "active"})
    return admin_user_object(target)


async def _count_delete(db: AsyncSession, stmt) -> int:
    result = await db.execute(stmt)
    return int(result.rowcount or 0)


async def hard_delete_user(db: AsyncSession, *, admin: User, user_id: str, confirm: str | None) -> dict:
    _require_admin(admin)
    target = await _load_target(db, user_id)
    _guard_self(admin, target, "delete")
    if not confirm or confirm.strip().lower() != (target.email or "").lower():
        raise ValidationAppError("confirm must match the user's email")
    if target.role == "admin":
        await _guard_last_admin(db, target, demoting=True)

    summary: dict[str, int] = {}
    uid = target.id
    # Explicit hard delete must remove current and superseded private evidence.
    # If object-store deletion fails, retain the DB references so ops can retry.
    from app.models.trust import TrustReview
    from app.integrations.storage.factory import get_storage_provider
    evidence_rows = (await db.scalars(select(TrustReview).where(TrustReview.user_id == uid))).all()
    keys = set()
    for review in evidence_rows:
        docs = [*review.documents, *(d for h in review.history for d in h.get("documents", []))]
        keys.update(d[k] for d in docs for k in ("key", "source") if d.get(k))
    if target.identity_document_object_key:
        keys.add(target.identity_document_object_key)
    for key in keys:
        await get_storage_provider().delete_object(object_key=key, public=False)
    summary["trust_reviews"] = await _count_delete(db, delete(TrustReview).where(TrustReview.user_id == uid))

    summary["sessions"] = await _count_delete(db, delete(SessionToken).where(SessionToken.user_id == uid))
    summary["oauth_accounts"] = await _count_delete(db, delete(OAuthAccount).where(OAuthAccount.user_id == uid))
    summary["notifications"] = await _count_delete(db, delete(Notification).where(Notification.user_id == uid))
    summary["presence"] = await _count_delete(db, delete(ChatPresence).where(ChatPresence.user_id == uid))
    summary["message_likes"] = await _count_delete(db, delete(MessageLike).where(MessageLike.user_id == uid))
    summary["conversation_pins"] = await _count_delete(db, delete(ConversationPin).where(ConversationPin.pinned_by_id == uid))
    summary["saved_properties"] = await _count_delete(db, delete(SavedProperty).where(SavedProperty.user_id == uid))
    summary["listing_idempotency"] = await _count_delete(
        db, delete(PropertyCreateIdempotency).where(PropertyCreateIdempotency.user_id == uid)
    )
    summary["reviews_written"] = await _count_delete(db, delete(Review).where(Review.author_id == uid))
    await db.execute(update(Review).where(Review.target_user_id == uid).values(target_user_id=None))
    summary["support_tickets"] = await _count_delete(db, delete(SupportTicket).where(SupportTicket.user_id == uid))

    listing_ids = list(await db.scalars(select(Property.id).where(Property.owner_user_id == uid)))
    if listing_ids:
        inspection_ids = list(await db.scalars(select(Inspection.id).where(Inspection.property_id.in_(listing_ids))))
        if inspection_ids:
            summary["inspection_reports"] = await _count_delete(
                db, delete(InspectionReport).where(InspectionReport.inspection_id.in_(inspection_ids))
            )
            summary["inspection_quotes"] = await _count_delete(
                db, delete(InspectionQuote).where(InspectionQuote.inspection_id.in_(inspection_ids))
            )
            summary["inspection_authorizations"] = await _count_delete(
                db, delete(InspectionAccessAuthorization).where(InspectionAccessAuthorization.inspection_id.in_(inspection_ids))
            )
            summary["inspections_on_listings"] = await _count_delete(
                db, delete(Inspection).where(Inspection.id.in_(inspection_ids))
            )
        summary["property_images"] = await _count_delete(
            db, delete(PropertyImage).where(PropertyImage.property_id.in_(listing_ids))
        )
        summary["saved_on_listings"] = await _count_delete(
            db, delete(SavedProperty).where(SavedProperty.property_id.in_(listing_ids))
        )
        summary["listing_idempotency_on_listings"] = await _count_delete(
            db, delete(PropertyCreateIdempotency).where(PropertyCreateIdempotency.property_id.in_(listing_ids))
        )
        summary["listings"] = await _count_delete(db, delete(Property).where(Property.id.in_(listing_ids)))

    await db.execute(update(Inspection).where(Inspection.seeker_id == uid).values(seeker_id=None))
    await db.execute(update(Inspection).where(Inspection.inspector_id == uid).values(inspector_id=None))
    await db.execute(update(Inspection).where(Inspection.suggested_by_user_id == uid).values(suggested_by_user_id=None))
    # Remaining inspection reports keep the historical inspector id as a snapshot.

    summary["roommate_connections"] = await _count_delete(
        db,
        delete(RoommateConnection).where(or_(RoommateConnection.seeker_id == uid, RoommateConnection.creator_id == uid)),
    )
    summary["roommate_listings"] = await _count_delete(db, delete(RoommateListing).where(RoommateListing.creator_id == uid))

    # Conversations where this user was the only other party are removed.
    conv_ids = list(
        await db.scalars(select(ConversationParticipant.conversation_id).where(ConversationParticipant.user_id == uid))
    )
    deleted_conversations = 0
    kept_messages = 0
    for conv_id in conv_ids:
        members = list(
            await db.scalars(
                select(ConversationParticipant.user_id).where(ConversationParticipant.conversation_id == conv_id)
            )
        )
        others = [member for member in members if member != uid]
        if len(others) <= 1:
            message_ids = list(await db.scalars(select(Message.id).where(Message.conversation_id == conv_id)))
            if message_ids:
                await db.execute(delete(MessageLike).where(MessageLike.message_id.in_(message_ids)))
                await db.execute(delete(ConversationPin).where(ConversationPin.conversation_id == conv_id))
                from app.models.messaging import MessageReply

                await db.execute(
                    delete(MessageReply).where(
                        or_(MessageReply.message_id.in_(message_ids), MessageReply.reply_to_id.in_(message_ids))
                    )
                )
            await db.execute(delete(Message).where(Message.conversation_id == conv_id))
            await db.execute(delete(ConversationParticipant).where(ConversationParticipant.conversation_id == conv_id))
            await db.execute(delete(Conversation).where(Conversation.id == conv_id))
            deleted_conversations += 1
        else:
            await db.execute(
                delete(ConversationParticipant).where(
                    ConversationParticipant.conversation_id == conv_id,
                    ConversationParticipant.user_id == uid,
                )
            )
            result = await db.execute(update(Message).where(Message.sender_id == uid).values(sender_id=None))
            kept_messages += int(result.rowcount or 0)
    summary["conversations"] = deleted_conversations
    summary["messages_anonymized"] = kept_messages
    await db.execute(update(Message).where(Message.sender_id == uid).values(sender_id=None))

    summary["payments_nulled"] = await _count_delete(
        db, update(Payment).where(Payment.payer_id == uid).values(payer_id=None)
    )
    await db.execute(update(Payment).where(Payment.rental_owner_id == uid).values(rental_owner_id=None))
    await db.execute(update(Payment).where(Payment.rental_agent_id == uid).values(rental_agent_id=None))
    await db.execute(update(PayoutAccount).where(PayoutAccount.user_id == uid).values(user_id=None))
    await db.execute(update(LedgerEntry).where(LedgerEntry.user_id == uid).values(user_id=None))
    await db.execute(update(AuditLog).where(AuditLog.actor_id == uid).values(actor_id=None))
    await db.execute(update(RentalIncident).where(RentalIncident.user_id == uid).values(user_id=None))
    await db.execute(update(AgentAgreement).where(AgentAgreement.landlord_id == uid).values(landlord_id=None))
    await db.execute(update(AgentAgreement).where(AgentAgreement.agent_id == uid).values(agent_id=None))
    await db.execute(update(AgentAgreement).where(AgentAgreement.proposer_id == uid).values(proposer_id=None))
    await db.execute(update(RentPaymentRequest).where(RentPaymentRequest.from_user_id == uid).values(from_user_id=None))
    await db.execute(update(RentPaymentRequest).where(RentPaymentRequest.to_user_id == uid).values(to_user_id=None))
    await db.execute(update(Property).where(Property.rented_by_user_id == uid).values(rented_by_user_id=None))
    await db.execute(update(Property).where(Property.agent_user_id == uid).values(agent_user_id=None))
    db.add(
        AuditLog(
            actor_id=admin.id,
            action="user.delete",
            target=uid,
            reason=f"{DELETED_LABEL} · {target.email}",
        )
    )
    await db.delete(target)
    await db.flush()
    summary["users"] = 1
    return {"deleted": True, "id": uid, "summary": summary}


async def list_admins(db: AsyncSession, *, admin: User) -> list[dict]:
    _require_admin(admin)
    rows = list((await db.scalars(select(User).where(User.role == "admin").order_by(User.created_at.asc()))).all())
    presence_rows = {}
    if rows:
        presence_rows = {
            row.user_id: row
            for row in (await db.scalars(select(ChatPresence).where(ChatPresence.user_id.in_([u.id for u in rows])))).all()
        }
    return [
        {
            "id": person.id,
            "name": person.display_name,
            "email": person.email,
            "created_at": _iso(person.created_at),
            "last_seen_at": _iso(presence_rows[person.id].last_seen_at) if person.id in presence_rows else None,
            "is_self": person.id == admin.id,
        }
        for person in rows
    ]


async def create_admin(
    db: AsyncSession, *, admin: User, email: str, password: str, display_name: str
) -> dict:
    _require_admin(admin)
    email = (email or "").strip().lower()
    display_name = (display_name or "").strip()
    if not email or "@" not in email:
        raise ValidationAppError("Valid email is required")
    if not password or len(password) < 10:
        raise ValidationAppError("password must be at least 10 characters")
    if not display_name:
        raise ValidationAppError("display_name is required")
    existing = await db.scalar(select(User.id).where(User.email == email))
    if existing:
        raise ConflictError("An account with this email already exists")
    person = User(
        email=email,
        password_hash=hash_password(password),
        role="admin",
        display_name=display_name,
        account_status="active",
        verification_status="verified",
        fanecto_verified=True,
        email_verified_at=utcnow(),
    )
    db.add(person)
    await db.flush()
    from app.services.admin_support import attach_admin_to_support_inbox

    await attach_admin_to_support_inbox(db, person)
    db.add(AuditLog(actor_id=admin.id, action="admin.create", target=person.id, reason=email))
    await db.flush()
    if person.created_at is None:
        await db.refresh(person, attribute_names=["created_at"])
    return {
        "id": person.id,
        "name": person.display_name,
        "email": person.email,
        "created_at": _iso(person.created_at),
        "last_seen_at": None,
        "is_self": False,
    }


async def revoke_admin(db: AsyncSession, *, admin: User, admin_id: str) -> dict:
    _require_admin(admin)
    target = await _load_target(db, admin_id)
    if target.role != "admin":
        raise NotFoundError("Admin not found")
    _guard_self(admin, target, "revoke")
    await _guard_last_admin(db, target, demoting=True)
    from app.services.admin_support import detach_admin_from_support_inbox

    await detach_admin_from_support_inbox(db, target.id)
    target.role = "seeker"
    target.account_status = "suspended"
    target.status_reason = "Admin access revoked"
    target.fanecto_verified = False
    await revoke_sessions(db, target.id)
    db.add(AuditLog(actor_id=admin.id, action="admin.revoke", target=target.id, reason=target.email))
    await db.flush()
    return {"revoked": True, "id": target.id, "role": target.role, "account_status": target.account_status}
