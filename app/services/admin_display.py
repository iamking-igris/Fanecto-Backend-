"""Human-readable labels for administrator queues and related console payloads.

Queue rows keep their existing `id`, `fields`, `date`, and `actions` keys.
Each row also gets `title`, `subtitle`, and a `display` object whose related
records are batch-loaded so the console never has to render raw UUIDs.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.storage.factory import stored_object_url
from app.integrations.storage.purposes import InvalidObjectKey, parse_object_key
from app.models.inspection import Inspection, InspectionQuote
from app.models.messaging import Conversation, ConversationParticipant
from app.models.payment import Payment, PayoutAccount, Refund
from app.models.platform import AgentAgreement, AuditLog, RentPaymentRequest, Review, SupportTicket
from app.models.property import Property
from app.models.roommate import RoommateConnection, RoommateListing
from app.models.user import User

_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

USER_ATTRS = (
    "target_user_id",
    "payer_id",
    "landlord_id",
    "agent_id",
    "inspector_id",
    "owner_user_id",
    "actor_id",
    "user_id",
    "author_id",
    "seeker_id",
    "from_user_id",
    "to_user_id",
    "creator_id",
    "rental_owner_id",
    "rental_agent_id",
    "management_agent_id",
    "proposer_id",
    "agent_user_id",
)


def looks_like_id(value: str | None) -> bool:
    return bool(value and _UUID.match(value.strip()))


def _contains(column, needle: str):
    return cast(column, String).icontains(needle, autoescape=True)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def naira(amount: int | None) -> str:
    return f"₦{int(amount or 0):,}"


def role_label(role: str | None) -> str:
    if not role:
        return "User"
    return role.replace("_", " ").title()


def avatar_url(user: User | None) -> str | None:
    if user is None or not user.avatar_object_key:
        return None
    try:
        parsed = parse_object_key(user.avatar_object_key)
    except InvalidObjectKey:
        return stored_object_url(user.avatar_object_key)
    if parsed.owner_id != user.id or parsed.purpose != "avatar":
        return None
    return stored_object_url(parsed.key)


def user_name(user: User | None, fallback: str = "Unknown user") -> str:
    if user is None:
        return fallback
    name = (user.display_name or "").strip()
    if name:
        return name
    return (user.email or "").strip() or fallback


def short_name(user: User | None, fallback: str = "Unknown") -> str:
    name = user_name(user, fallback)
    parts = name.split()
    if len(parts) >= 2 and parts[-1]:
        return f"{parts[0]} {parts[-1][0]}."
    return name


def user_card(user: User | None, user_id: str | None = None) -> dict[str, Any] | None:
    uid = user.id if user is not None else user_id
    if not uid:
        return None
    return {
        "id": uid,
        "name": user_name(user),
        "email": user.email if user is not None else None,
        "role": user.role if user is not None else None,
        "avatar_url": avatar_url(user),
    }


def property_card(prop: Property | None, property_id: str | None = None) -> dict[str, Any] | None:
    pid = prop.id if prop is not None else property_id
    if not pid:
        return None
    area = None
    location = None
    if prop is not None:
        area = prop.area
        location = ", ".join(part for part in (prop.area, prop.city, prop.state) if part)
    return {
        "id": pid,
        "title": prop.title if prop is not None else "Unknown property",
        "area": area,
        "location": location,
        "status": prop.status if prop is not None else None,
    }


def inspection_card(
    inspection: Inspection | None,
    inspection_id: str | None,
    properties: dict[str, Property],
) -> dict[str, Any] | None:
    iid = inspection.id if inspection is not None else inspection_id
    if not iid:
        return None
    prop = properties.get(inspection.property_id) if inspection is not None else None
    return {
        "id": iid,
        "property_title": prop.title if prop is not None else None,
        "scheduled_at": _iso(inspection.scheduled_at) if inspection is not None else None,
        "status": inspection.status if inspection is not None else None,
    }


def payment_card(payment: Payment | None, payment_id: str | None = None) -> dict[str, Any] | None:
    pid = payment.id if payment is not None else payment_id
    if not pid:
        return None
    return {
        "id": pid,
        "amount": payment.amount if payment is not None else None,
        "kind": payment.kind if payment is not None else None,
        "status": payment.status if payment is not None else None,
    }


class DisplayIndex:
    def __init__(self) -> None:
        self.users: dict[str, User] = {}
        self.properties: dict[str, Property] = {}
        self.inspections: dict[str, Inspection] = {}
        self.payments: dict[str, Payment] = {}
        self.listings: dict[str, RoommateListing] = {}
        self.participants: dict[str, list[User]] = {}
        self.tickets: dict[str, SupportTicket] = {}
        self.agreements: dict[str, AgentAgreement] = {}
        self.conversations: dict[str, Conversation] = {}
        self.reviews: dict[str, Review] = {}
        self.payouts: dict[str, PayoutAccount] = {}
        self.connections: dict[str, RoommateConnection] = {}
        self.quotes: dict[str, InspectionQuote] = {}
        self.refunds: dict[str, Refund] = {}
        self.rent: dict[str, RentPaymentRequest] = {}

    def user(self, user_id: str | None) -> User | None:
        return self.users.get(user_id) if user_id else None

    def prop(self, property_id: str | None) -> Property | None:
        return self.properties.get(property_id) if property_id else None

    def inspection(self, inspection_id: str | None) -> Inspection | None:
        return self.inspections.get(inspection_id) if inspection_id else None

    def payment(self, payment_id: str | None) -> Payment | None:
        return self.payments.get(payment_id) if payment_id else None


async def _load_by_ids(db: AsyncSession, model, ids: set[str]) -> dict[str, Any]:
    if not ids:
        return {}
    rows = (await db.scalars(select(model).where(model.id.in_(ids)))).all()
    return {row.id: row for row in rows}


def _add(bucket: set[str], value: str | None) -> None:
    if value:
        bucket.add(value)


async def load_display_index(db: AsyncSession, kind: str, rows: list[Any]) -> DisplayIndex:
    index = DisplayIndex()
    if not rows:
        return index

    user_ids: set[str] = set()
    property_ids: set[str] = set()
    inspection_ids: set[str] = set()
    payment_ids: set[str] = set()
    conversation_ids: set[str] = set()
    listing_ids: set[str] = set()
    target_ids: set[str] = set()

    for row in rows:
        if isinstance(row, User):
            user_ids.add(row.id)
        for attr in USER_ATTRS:
            _add(user_ids, getattr(row, attr, None))
        _add(property_ids, getattr(row, "property_id", None))
        _add(inspection_ids, getattr(row, "inspection_id", None))
        _add(payment_ids, getattr(row, "payment_id", None))
        if kind == "reviews":
            work_id = getattr(row, "work_id", None)
            if row.inspection_id:
                inspection_ids.add(row.inspection_id)
            elif work_id:
                payment_ids.add(work_id)
                inspection_ids.add(work_id)
        if kind == "communications":
            conversation_ids.add(row.id)
            _add(listing_ids, getattr(row, "roommate_listing_id", None))
        if kind == "connections":
            _add(listing_ids, getattr(row, "listing_id", None))
            _add(payment_ids, getattr(row, "payment_id", None))
        if kind == "rooms":
            listing_ids.add(row.id)
        if kind in ("audit", "announcements") and looks_like_id(getattr(row, "target", None)):
            target_ids.add(row.target)

    if target_ids:
        user_ids.update(target_ids)
        property_ids.update(target_ids)
        inspection_ids.update(target_ids)
        payment_ids.update(target_ids)
        conversation_ids.update(target_ids)
        listing_ids.update(target_ids)

    index.inspections = await _load_by_ids(db, Inspection, inspection_ids)
    for inspection in index.inspections.values():
        _add(property_ids, inspection.property_id)
        _add(user_ids, inspection.seeker_id)
        _add(user_ids, inspection.inspector_id)

    index.payments = await _load_by_ids(db, Payment, payment_ids)
    for payment in index.payments.values():
        _add(user_ids, payment.payer_id)
        _add(user_ids, payment.rental_owner_id)
        _add(user_ids, payment.rental_agent_id)
        _add(property_ids, payment.property_id)
        if payment.inspection_id and payment.inspection_id not in index.inspections:
            inspection_ids.add(payment.inspection_id)

    missing_inspections = inspection_ids - set(index.inspections)
    if missing_inspections:
        extra = await _load_by_ids(db, Inspection, missing_inspections)
        index.inspections.update(extra)
        for inspection in extra.values():
            _add(property_ids, inspection.property_id)
            _add(user_ids, inspection.seeker_id)
            _add(user_ids, inspection.inspector_id)

    index.listings = await _load_by_ids(db, RoommateListing, listing_ids)
    for listing in index.listings.values():
        _add(user_ids, listing.creator_id)

    index.properties = await _load_by_ids(db, Property, property_ids)
    for prop in index.properties.values():
        _add(user_ids, prop.owner_user_id)
        _add(user_ids, prop.agent_user_id)

    if conversation_ids:
        index.conversations = await _load_by_ids(db, Conversation, conversation_ids)
        participant_rows = (
            await db.scalars(
                select(ConversationParticipant).where(
                    ConversationParticipant.conversation_id.in_(conversation_ids)
                )
            )
        ).all()
        for part in participant_rows:
            _add(user_ids, part.user_id)
        index.users = await _load_by_ids(db, User, user_ids)
        grouped: dict[str, list[User]] = {cid: [] for cid in conversation_ids}
        for part in participant_rows:
            person = index.users.get(part.user_id)
            if person is not None:
                grouped.setdefault(part.conversation_id, []).append(person)
        index.participants = grouped
    else:
        index.users = await _load_by_ids(db, User, user_ids)

    if target_ids:
        index.tickets = await _load_by_ids(db, SupportTicket, target_ids)
        index.agreements = await _load_by_ids(db, AgentAgreement, target_ids)
        index.reviews = await _load_by_ids(db, Review, target_ids)
        index.quotes = await _load_by_ids(db, InspectionQuote, target_ids)
        index.refunds = await _load_by_ids(db, Refund, target_ids)
        index.rent = await _load_by_ids(db, RentPaymentRequest, target_ids)
        index.connections = await _load_by_ids(db, RoommateConnection, target_ids)
        payout_rows = (
            await db.scalars(select(PayoutAccount).where(PayoutAccount.id.in_(target_ids)))
        ).all()
        index.payouts = {row.id: row for row in payout_rows}

        extra_users: set[str] = set()
        extra_props: set[str] = set()
        extra_inspections: set[str] = set()
        extra_payments: set[str] = set()
        for ticket in index.tickets.values():
            _add(extra_users, ticket.user_id)
        for agreement in index.agreements.values():
            _add(extra_users, agreement.landlord_id)
            _add(extra_users, agreement.agent_id)
            _add(extra_props, agreement.property_id)
        for review in index.reviews.values():
            _add(extra_users, review.author_id)
            _add(extra_users, review.target_user_id)
            _add(extra_inspections, review.inspection_id)
        for refund in index.refunds.values():
            _add(extra_payments, refund.payment_id)
            _add(extra_inspections, refund.inspection_id)
        for rent in index.rent.values():
            _add(extra_users, rent.from_user_id)
            _add(extra_users, rent.to_user_id)
            _add(extra_props, rent.property_id)
        for connection in index.connections.values():
            _add(extra_users, connection.seeker_id)
            _add(extra_users, connection.creator_id)
            _add(listing_ids, connection.listing_id)
        for payout in index.payouts.values():
            _add(extra_users, payout.user_id)
        for quote in index.quotes.values():
            _add(extra_inspections, quote.inspection_id)

        if extra_inspections - set(index.inspections):
            extra = await _load_by_ids(db, Inspection, extra_inspections - set(index.inspections))
            index.inspections.update(extra)
            for inspection in extra.values():
                _add(extra_props, inspection.property_id)
                _add(extra_users, inspection.seeker_id)
                _add(extra_users, inspection.inspector_id)
        if extra_payments - set(index.payments):
            extra = await _load_by_ids(db, Payment, extra_payments - set(index.payments))
            index.payments.update(extra)
            for payment in extra.values():
                _add(extra_users, payment.payer_id)
                _add(extra_props, payment.property_id)
        if extra_props - set(index.properties):
            extra = await _load_by_ids(db, Property, extra_props - set(index.properties))
            index.properties.update(extra)
            for prop in extra.values():
                _add(extra_users, prop.owner_user_id)
        missing_users = extra_users - set(index.users)
        if missing_users:
            index.users.update(await _load_by_ids(db, User, missing_users))

    return index


def resolve_target(target: str, index: DisplayIndex) -> dict[str, Any]:
    if not looks_like_id(target):
        return {"kind": "text", "id": None, "label": target, "value": target}

    user = index.user(target)
    if user is not None:
        return {
            "kind": "user",
            "id": user.id,
            "label": f"{user_name(user)} ({role_label(user.role)})",
            "user": user_card(user),
        }
    prop = index.prop(target)
    if prop is not None:
        return {
            "kind": "property",
            "id": prop.id,
            "label": prop.title,
            "property": property_card(prop),
        }
    inspection = index.inspection(target)
    if inspection is not None:
        card = inspection_card(inspection, inspection.id, index.properties)
        title = card["property_title"] or "Inspection"
        return {"kind": "inspection", "id": inspection.id, "label": title, "inspection": card}
    payment = index.payment(target)
    if payment is not None:
        payer = index.user(payment.payer_id)
        label = f"{naira(payment.amount)} {payment.kind} from {short_name(payer)}"
        return {
            "kind": "payment",
            "id": payment.id,
            "label": label,
            "payment": payment_card(payment),
        }
    listing = index.listings.get(target)
    if listing is not None:
        return {"kind": "roommate_listing", "id": listing.id, "label": listing.title}
    conversation = index.conversations.get(target)
    if conversation is not None:
        names = ", ".join(user_name(p) for p in index.participants.get(conversation.id, []))
        return {
            "kind": "conversation",
            "id": conversation.id,
            "label": names or conversation.context,
        }
    ticket = index.tickets.get(target)
    if ticket is not None:
        owner = index.user(ticket.user_id)
        return {
            "kind": "support",
            "id": ticket.id,
            "label": f"{ticket.subject} · {user_name(owner)}",
        }
    agreement = index.agreements.get(target)
    if agreement is not None:
        landlord = index.user(agreement.landlord_id)
        agent = index.user(agreement.agent_id)
        return {
            "kind": "agreement",
            "id": agreement.id,
            "label": f"Landlord {short_name(landlord)} × Agent {short_name(agent)}",
        }
    review = index.reviews.get(target)
    if review is not None:
        author = index.user(review.author_id)
        subject = index.user(review.target_user_id)
        return {
            "kind": "review",
            "id": review.id,
            "label": f"{short_name(author)} → {short_name(subject)} ({role_label(review.target_role)})",
        }
    quote = index.quotes.get(target)
    if quote is not None:
        inspection = index.inspection(quote.inspection_id)
        card = inspection_card(inspection, quote.inspection_id, index.properties)
        return {
            "kind": "quote",
            "id": quote.id,
            "label": (card or {}).get("property_title") or "Inspection quote",
        }
    refund = index.refunds.get(target)
    if refund is not None:
        payment = index.payment(refund.payment_id)
        payer = index.user(payment.payer_id) if payment is not None else None
        return {
            "kind": "refund",
            "id": refund.id,
            "label": f"{naira(refund.amount)} refund to {short_name(payer)}",
        }
    rent = index.rent.get(target)
    if rent is not None:
        return {
            "kind": "rent",
            "id": rent.id,
            "label": rent.property_title or (index.prop(rent.property_id).title if index.prop(rent.property_id) else "Rent request"),
        }
    connection = index.connections.get(target)
    if connection is not None:
        listing = index.listings.get(connection.listing_id)
        seeker = index.user(connection.seeker_id)
        return {
            "kind": "connection",
            "id": connection.id,
            "label": f"{listing.title if listing else 'Roommate listing'} · {user_name(seeker)}",
        }
    payout = index.payouts.get(target)
    if payout is not None:
        owner = index.user(payout.user_id)
        return {
            "kind": "payout",
            "id": payout.id,
            "label": user_name(owner),
        }
    return {"kind": "id", "id": target, "label": "Related record", "value": target}


def _kind_label(kind: str) -> str:
    return {
        "rental": "rent",
        "inspection": "inspection",
        "roommate": "roommate fee",
    }.get(kind, kind or "payment")


def present_row(kind: str, row: Any, index: DisplayIndex) -> dict[str, Any]:
    display: dict[str, Any] = {}
    title = ""
    subtitle = ""

    if isinstance(row, User):
        display["user"] = user_card(row)
        title = user_name(row)
        bits = [row.email, role_label(row.role)]
        if kind == "identity":
            bits.append(row.verification_status)
        elif kind == "suspended":
            bits.append(row.account_status)
        subtitle = " · ".join(bit for bit in bits if bit)
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "communications":
        prop = index.prop(row.property_id)
        inspection = index.inspection(row.inspection_id)
        listing = index.listings.get(row.roommate_listing_id) if row.roommate_listing_id else None
        people = index.participants.get(row.id, [])
        display["property"] = property_card(prop, row.property_id)
        display["inspection"] = inspection_card(inspection, row.inspection_id, index.properties)
        display["participants"] = [user_card(person) for person in people]
        if listing is not None:
            display["roommate_listing"] = {
                "id": listing.id,
                "title": listing.title,
                "location": listing.location,
                "status": listing.status,
            }
        names = " · ".join(user_name(person) for person in people) or "Conversation"
        title = (prop.title if prop is not None else None) or (
            listing.title if listing is not None else None
        ) or f"{role_label(row.context)} conversation"
        subtitle = names
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind in ("audit", "announcements"):
        actor = index.user(row.actor_id)
        target = resolve_target(row.target, index)
        display["actor"] = user_card(actor, row.actor_id)
        display["target"] = target
        if kind == "announcements":
            title = row.target
            subtitle = f"{user_name(actor, 'System')} · {row.reason or 'announcement'}"
        else:
            title = f"{user_name(actor, 'System')} · {row.action}"
            subtitle = target.get("label") or row.target
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "listings":
        owner = index.user(row.owner_user_id)
        agent = index.user(row.agent_user_id)
        display["property"] = property_card(row)
        display["owner"] = user_card(owner, row.owner_user_id)
        display["agent"] = user_card(agent, row.agent_user_id)
        title = row.title
        subtitle = user_name(owner)
        if agent is not None:
            subtitle = f"{subtitle} · Agent {user_name(agent)}"
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "inspections":
        prop = index.prop(row.property_id)
        inspector = index.user(row.inspector_id)
        seeker = index.user(row.seeker_id)
        display["property"] = property_card(prop, row.property_id)
        display["inspector"] = user_card(inspector, row.inspector_id)
        display["seeker"] = user_card(seeker, row.seeker_id)
        display["inspection"] = inspection_card(row, row.id, index.properties)
        title = prop.title if prop is not None else "Inspection"
        subtitle = f"Inspector {user_name(inspector)}"
        if seeker is not None:
            subtitle = f"{subtitle} · {user_name(seeker)}"
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "quotes":
        inspection = index.inspection(row.inspection_id)
        prop = index.prop(inspection.property_id) if inspection is not None else None
        inspector = index.user(inspection.inspector_id) if inspection is not None else None
        display["inspection"] = inspection_card(inspection, row.inspection_id, index.properties)
        display["property"] = property_card(prop, inspection.property_id if inspection else None)
        display["inspector"] = user_card(inspector, inspection.inspector_id if inspection else None)
        title = f"{naira(row.total_payable)} quote"
        if prop is not None:
            title = f"{title} · {prop.title}"
        subtitle = f"Inspector {user_name(inspector)}" if inspector or inspection else row.status
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "agreements":
        landlord = index.user(row.landlord_id)
        agent = index.user(row.agent_id)
        prop = index.prop(row.property_id)
        display["landlord"] = user_card(landlord, row.landlord_id)
        display["agent"] = user_card(agent, row.agent_id)
        display["property"] = property_card(prop, row.property_id)
        title = f"Landlord {short_name(landlord)} × Agent {short_name(agent)}"
        subtitle = prop.title if prop is not None else row.status
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "rooms":
        creator = index.user(row.creator_id)
        display["creator"] = user_card(creator, row.creator_id)
        display["roommate_listing"] = {
            "id": row.id,
            "title": row.title,
            "location": row.location,
            "status": row.status,
        }
        title = row.title
        subtitle = f"{user_name(creator)} · {row.location}"
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "connections":
        listing = index.listings.get(row.listing_id)
        seeker = index.user(row.seeker_id)
        creator = index.user(row.creator_id)
        display["seeker"] = user_card(seeker, row.seeker_id)
        display["creator"] = user_card(creator, row.creator_id)
        display["roommate_listing"] = (
            {
                "id": listing.id,
                "title": listing.title,
                "location": listing.location,
                "status": listing.status,
            }
            if listing is not None
            else {"id": row.listing_id, "title": "Unknown listing", "location": None, "status": None}
        )
        title = listing.title if listing is not None else "Roommate connection"
        subtitle = f"{user_name(seeker)} → {user_name(creator)}"
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "payments":
        payer = index.user(row.payer_id)
        prop = index.prop(row.property_id)
        inspection = index.inspection(row.inspection_id)
        display["payer"] = user_card(payer, row.payer_id)
        display["property"] = property_card(prop, row.property_id)
        display["inspection"] = inspection_card(inspection, row.inspection_id, index.properties)
        display["payment"] = payment_card(row)
        title = f"{naira(row.amount)} {_kind_label(row.kind)} from {short_name(payer)}"
        subtitle = prop.title if prop is not None else (
            inspection_card(inspection, row.inspection_id, index.properties) or {}
        ).get("property_title") or row.status
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "rent":
        prop = index.prop(row.property_id)
        sender = index.user(row.from_user_id)
        recipient = index.user(row.to_user_id)
        display["property"] = property_card(prop, row.property_id)
        display["from_user"] = user_card(sender, row.from_user_id)
        display["to_user"] = user_card(recipient, row.to_user_id)
        display["landlord"] = user_card(sender, row.from_user_id)
        title = f"{naira(row.total_payable)} rent"
        if prop is not None:
            title = f"{title} · {prop.title}"
        elif row.property_title:
            title = f"{title} · {row.property_title}"
        subtitle = f"{user_name(recipient)} · from {user_name(sender)}"
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "refunds":
        payment = index.payment(row.payment_id)
        payer = index.user(payment.payer_id) if payment is not None else None
        prop = index.prop(payment.property_id) if payment is not None else None
        inspection = index.inspection(row.inspection_id or (payment.inspection_id if payment else None))
        display["payment"] = payment_card(payment, row.payment_id)
        display["payer"] = user_card(payer, payment.payer_id if payment else None)
        display["property"] = property_card(prop, payment.property_id if payment else None)
        display["inspection"] = inspection_card(
            inspection,
            row.inspection_id or (payment.inspection_id if payment else None),
            index.properties,
        )
        title = f"{naira(row.amount)} refund to {short_name(payer)}"
        subtitle = prop.title if prop is not None else (payment.kind if payment is not None else row.status)
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "payouts":
        owner = index.user(row.user_id)
        display["user"] = user_card(owner, row.user_id)
        title = user_name(owner)
        subtitle = f"{row.bank_name} · {row.account_name}"
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "reviews":
        author = index.user(row.author_id)
        subject = index.user(row.target_user_id)
        inspection = index.inspection(row.inspection_id)
        payment = None if row.inspection_id else index.payment(row.work_id)
        if inspection is None and payment is not None:
            inspection = index.inspection(payment.inspection_id)
        prop = None
        if inspection is not None:
            prop = index.prop(inspection.property_id)
        elif payment is not None:
            prop = index.prop(payment.property_id)
        display["author"] = user_card(author, row.author_id)
        display["reviewer"] = display["author"]
        display["target"] = user_card(subject, row.target_user_id)
        display["property"] = property_card(
            prop,
            (inspection.property_id if inspection is not None else None)
            or (payment.property_id if payment is not None else None),
        )
        display["inspection"] = inspection_card(
            inspection, row.inspection_id or (payment.inspection_id if payment else None), index.properties
        )
        display["payment"] = payment_card(payment, None if row.inspection_id else row.work_id)
        display["rating"] = row.rating
        display["comment"] = row.comment
        display["hidden"] = row.hidden
        display["created_at"] = _iso(row.created_at)
        display["target_role"] = row.target_role
        title = f"{short_name(author)} → {short_name(subject)} ({role_label(row.target_role)})"
        subtitle = prop.title if prop is not None else (row.comment or f"{row.rating} stars")
        return {"title": title, "subtitle": subtitle, "display": display}

    if kind == "support":
        owner = index.user(row.user_id)
        display["user"] = user_card(owner, row.user_id)
        title = row.subject
        subtitle = user_name(owner)
        return {"title": title, "subtitle": subtitle, "display": display}

    title = getattr(row, "title", None) or getattr(row, "subject", None) or kind
    return {"title": str(title), "subtitle": "", "display": display}


async def present_rows(db: AsyncSession, kind: str, rows: list[Any]) -> list[dict[str, Any]]:
    index = await load_display_index(db, kind, rows)
    return [present_row(kind, row, index) for row in rows]


def _user_ids_matching(needle: str):
    return select(User.id).where(or_(_contains(User.display_name, needle), _contains(User.email, needle)))


def _property_ids_matching(needle: str):
    return select(Property.id).where(
        or_(
            _contains(Property.title, needle),
            _contains(Property.area, needle),
            _contains(Property.city, needle),
            _contains(Property.state, needle),
        )
    )


def _inspection_ids_matching(needle: str):
    return select(Inspection.id).where(
        or_(
            Inspection.property_id.in_(_property_ids_matching(needle)),
            Inspection.inspector_id.in_(_user_ids_matching(needle)),
            Inspection.seeker_id.in_(_user_ids_matching(needle)),
        )
    )


def _payment_ids_matching(needle: str):
    return select(Payment.id).where(
        or_(
            Payment.payer_id.in_(_user_ids_matching(needle)),
            Payment.property_id.in_(_property_ids_matching(needle)),
            Payment.inspection_id.in_(_inspection_ids_matching(needle)),
        )
    )


def related_search_clauses(kind: str, model, needle: str) -> list[Any]:
    """Extra OR clauses so `q` matches resolved names, emails, and titles."""
    users = _user_ids_matching(needle)
    properties = _property_ids_matching(needle)
    inspections = _inspection_ids_matching(needle)
    payments = _payment_ids_matching(needle)
    clauses: list[Any] = []

    if model is User:
        clauses.append(_contains(User.email, needle))
        clauses.append(_contains(User.display_name, needle))
        return clauses

    if kind == "communications":
        clauses.append(Conversation.property_id.in_(properties))
        clauses.append(Conversation.inspection_id.in_(inspections))
        clauses.append(
            Conversation.id.in_(
                select(ConversationParticipant.conversation_id).where(
                    ConversationParticipant.user_id.in_(users)
                )
            )
        )
        clauses.append(
            Conversation.roommate_listing_id.in_(
                select(RoommateListing.id).where(_contains(RoommateListing.title, needle))
            )
        )
    elif kind in ("audit", "announcements"):
        clauses.append(AuditLog.actor_id.in_(users))
        clauses.append(AuditLog.target.in_(users))
        clauses.append(AuditLog.target.in_(properties))
        clauses.append(AuditLog.target.in_(inspections))
        clauses.append(AuditLog.target.in_(payments))
    elif kind == "listings":
        clauses.append(Property.owner_user_id.in_(users))
        clauses.append(Property.agent_user_id.in_(users))
        clauses.append(_contains(Property.area, needle))
        clauses.append(_contains(Property.title, needle))
    elif kind == "inspections":
        clauses.append(Inspection.property_id.in_(properties))
        clauses.append(Inspection.inspector_id.in_(users))
        clauses.append(Inspection.seeker_id.in_(users))
    elif kind == "quotes":
        clauses.append(InspectionQuote.inspection_id.in_(inspections))
    elif kind == "agreements":
        clauses.append(AgentAgreement.landlord_id.in_(users))
        clauses.append(AgentAgreement.agent_id.in_(users))
        clauses.append(AgentAgreement.property_id.in_(properties))
    elif kind == "rooms":
        clauses.append(RoommateListing.creator_id.in_(users))
        clauses.append(_contains(RoommateListing.location, needle))
        clauses.append(_contains(RoommateListing.title, needle))
    elif kind == "connections":
        clauses.append(RoommateConnection.seeker_id.in_(users))
        clauses.append(RoommateConnection.creator_id.in_(users))
        clauses.append(
            RoommateConnection.listing_id.in_(
                select(RoommateListing.id).where(_contains(RoommateListing.title, needle))
            )
        )
    elif kind == "payments":
        clauses.append(Payment.payer_id.in_(users))
        clauses.append(Payment.property_id.in_(properties))
        clauses.append(Payment.inspection_id.in_(inspections))
        clauses.append(Payment.rental_owner_id.in_(users))
        clauses.append(Payment.rental_agent_id.in_(users))
    elif kind == "rent":
        clauses.append(RentPaymentRequest.property_id.in_(properties))
        clauses.append(RentPaymentRequest.from_user_id.in_(users))
        clauses.append(RentPaymentRequest.to_user_id.in_(users))
        clauses.append(_contains(RentPaymentRequest.property_title, needle))
        clauses.append(_contains(RentPaymentRequest.tenant_name, needle))
        clauses.append(_contains(RentPaymentRequest.provider_name, needle))
    elif kind == "refunds":
        clauses.append(Refund.payment_id.in_(payments))
        clauses.append(Refund.inspection_id.in_(inspections))
    elif kind == "payouts":
        clauses.append(PayoutAccount.user_id.in_(users))
        clauses.append(_contains(PayoutAccount.account_name, needle))
        clauses.append(_contains(PayoutAccount.bank_name, needle))
    elif kind == "reviews":
        clauses.append(Review.target_user_id.in_(users))
        clauses.append(Review.author_id.in_(users))
        clauses.append(Review.inspection_id.in_(inspections))
        clauses.append(Review.work_id.in_(payments))
        clauses.append(_contains(Review.comment, needle))
    elif kind == "support":
        clauses.append(SupportTicket.user_id.in_(users))
        clauses.append(_contains(SupportTicket.subject, needle))

    return clauses


async def present_audit_logs(db: AsyncSession, rows: list[AuditLog]) -> list[dict[str, Any]]:
    presented = await present_rows(db, "audit", rows)
    out = []
    for row, extra in zip(rows, presented):
        out.append(
            {
                "id": row.id,
                "actor_id": row.actor_id,
                "action": row.action,
                "target": row.target,
                "reason": row.reason,
                "created_at": row.created_at,
                **extra,
            }
        )
    return out
