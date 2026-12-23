"""Administratively approved Paystack payouts, isolated by environment."""
import asyncio
import logging
import hashlib
import hmac
import re
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import Column, Integer, String, DateTime, UniqueConstraint, select, update
from sqlalchemy.exc import IntegrityError

from app.api.deps import get_current_user
from app.core.config import get_settings
from app.core.exceptions import ForbiddenError
from app.core.security import verify_password
from app.database.base import Base
from app.database.session import get_db
from app.models import User, Payment, Refund, RentPaymentRequest, Inspection, InspectionQuote, Notification
from app.models.property import Property

router = APIRouter(prefix="/payouts", tags=["Provider payouts"])
class RedactResolve(logging.Filter):
    def filter(self, record):
        return "/bank/resolve?" not in record.getMessage()


logging.getLogger("httpx").addFilter(RedactResolve())
roles = {"landlord", "agent", "inspector"}


def now():
    return datetime.now(timezone.utc)


class DestinationFields:

    uid = Column(String(36), primary_key=True)
    bank = Column(String(160), nullable=False)
    last4 = Column(String(4), nullable=False)
    name = Column(String(200), nullable=False)
    recipient = Column(String(128), nullable=False)
    version = Column(String(32), nullable=False)
    confirmed = Column(DateTime(timezone=True), default=now, nullable=False)


class TransferFields:

    ref = Column(String(64), primary_key=True, default=lambda: "fan-" + uuid.uuid4().hex)
    payment = Column(String(36), nullable=False)
    uid = Column(String(36), nullable=False, index=True)
    amount = Column(Integer, nullable=False)
    kind = Column(String(20), nullable=False)
    recipient = Column(String(128), nullable=False)
    destination = Column(String(32), nullable=False)
    last4 = Column(String(4), nullable=False)
    admin = Column(String(36), nullable=False)
    status = Column(String(24), nullable=False, default="approved")
    created = Column(DateTime(timezone=True), default=now, nullable=False)


class Destination(DestinationFields, Base):
    __tablename__ = "sandbox_destinations"


class LiveDestination(DestinationFields, Base):
    __tablename__ = "live_destinations"


class Transfer(TransferFields, Base):
    __tablename__ = "sandbox_transfers"
    __table_args__ = (UniqueConstraint("payment", "uid"),)


class LiveTransfer(TransferFields, Base):
    __tablename__ = "live_transfers"
    __table_args__ = (UniqueConstraint("payment", "uid"),)


def payout_mode():
    s = get_settings()
    if not s.is_production and s.payout_test_enabled and s.payment_secret_key.startswith("sk_test_"):
        return "test"
    if s.is_production and s.payout_live_enabled and s.payment_secret_key.startswith("sk_live_"):
        return "live"
    raise HTTPException(503, "Payouts are disabled for this environment.")


def key():
    payout_mode()
    return get_settings().payment_secret_key


def destination_model():
    return LiveDestination if payout_mode() == "live" else Destination


def transfer_model():
    return LiveTransfer if payout_mode() == "live" else Transfer


def payment_providers():
    return ("paystack",) if payout_mode() == "live" else ("mock", "paystack_test")


def provider(user=Depends(get_current_user)):
    if user.role not in roles or user.account_status != "active":
        raise HTTPException(403, "Active provider required")
    key()
    return user


def admin(user=Depends(get_current_user)):
    if user.role != "admin" or user.account_status != "active":
        raise HTTPException(403, "Administrator required")
    key()
    return user


logger = logging.getLogger(__name__)


# Bank account resolution can be slow during banking partner degradation.
# Retry only this read-only request (never a POST, recipient creation or transfer).
RESOLVE_ATTEMPTS = 2
RESOLVE_TIMEOUT = 15.0
RESOLVE_RETRY_TIMEOUT = 25.0
RESOLVE_BACKOFF = 0.75
TRANSIENT_STATUSES = {408, 500, 502, 503, 504}


async def pay(path, payload=None, params=None):
    secret = key()
    resolving = path == "bank/resolve" and payload is None
    operation = "bank/resolve" if resolving else path.split("/")[0]
    attempts = RESOLVE_ATTEMPTS if resolving else 1
    status, failure = None, "unknown"
    for attempt in range(1, attempts + 1):
        timeout = (RESOLVE_TIMEOUT if attempt == 1 else RESOLVE_RETRY_TIMEOUT) if resolving else (15.0 if path == "transferrecipient" else 8.0)
        status, failure = None, "transport"
        started = time.monotonic()
        try:
            # A wall-clock deadline also bounds slow responses that continuously
            # deliver small chunks (HTTPX timeouts alone are per operation).
            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5.0)) as client:
                    r = await client.request(
                        "POST" if payload is not None else "GET",
                        "https://api.paystack.co/" + path,
                        headers={"Authorization": "Bearer " + secret, "Accept": "application/json"},
                        json=payload, params=params,
                    )
                    status = r.status_code
                    failure = "http_error" if not r.is_success else "invalid_json"
                    try:
                        result = r.json()
                    except ValueError:
                        result = None
                    if isinstance(result, dict) and r.is_success:
                        if result.get("status") is True and result.get("data") is not None:
                            return result
                        failure = "provider_rejected" if result.get("status") is False else "invalid_response"
        except (TimeoutError, httpx.TimeoutException):
            failure = "timeout"
        except (httpx.NetworkError, httpx.RemoteProtocolError):
            failure = "network"
        except httpx.HTTPError:
            failure = "transport"

        # Fixed categories only: no account numbers, names, raw messages,
        # URLs, API secrets, or response bodies.
        logger.warning(
            "Paystack payout operation=%s upstream_status=%s failure=%s attempt=%s elapsed_ms=%s",
            operation, status, failure, attempt, int((time.monotonic() - started) * 1000),
        )
        transient = status in TRANSIENT_STATUSES or (status is None and failure in {"timeout", "network"})
        if resolving and transient and attempt < attempts:
            await asyncio.sleep(RESOLVE_BACKOFF)
            continue
        break

    if status in (401, 403):
        raise HTTPException(503, "Paystack rejected the payout credentials or permissions. Contact Fanecto support.")
    if status == 429:
        raise HTTPException(429, "Paystack is temporarily rate limiting requests. Wait a few minutes before retrying.")
    if resolving and status in (400, 404, 422):
        message = "Paystack could not verify this bank account. Check the bank and account number."
        if payout_mode() == "test":
            message += " For test mode, use Zenith Bank (057), 1000000001."
        raise HTTPException(422, message)
    if path == "bank":
        raise HTTPException(502, "Paystack bank directory is unavailable. Retry shortly.")
    if resolving:
        # A small, explicit code is safe for the frontend to interpret without
        # exposing Paystack's arbitrary response body.
        if failure == "timeout" or status in (408, 504):
            raise HTTPException(504, {"code": "payout_resolve_timeout"})
        if status in TRANSIENT_STATUSES:
            raise HTTPException(502, {"code": "payout_resolve_upstream"})
        if failure in {"network", "transport"}:
            raise HTTPException(502, {"code": "payout_resolve_network"})
        raise HTTPException(502, {"code": "payout_resolve_response"})
    if path == "transferrecipient":
        raise HTTPException(502, "Paystack could not create the payout recipient. No payout account was changed. Retry shortly.")
    raise HTTPException(502, "Paystack could not confirm this request. Check the details and retry.")


_directory = {}
_attempts = defaultdict(deque)


def limit(uid):
    queue = _attempts[uid]
    while queue and queue[0] < time.monotonic() - 60:
        queue.popleft()
    if len(queue) >= 10:
        raise HTTPException(429, "Wait a minute before trying again.")
    queue.append(time.monotonic())


@router.get("/banks")
async def banks(user=Depends(provider)):
    if _directory.get("mode") == payout_mode() and _directory.get("expires", 0) > time.monotonic():
        return _directory["rows"]
    rows = {}
    for page in range(1, 21):
        res = await pay("bank", params={"country": "nigeria", "currency": "NGN", "perPage": 100, "page": page})
        before = len(rows)
        for b in res["data"]:
            if b.get("active") and not b.get("is_deleted") and b.get("code"):
                rows[b["code"]] = b["name"]
        if len(res["data"]) < 100 or len(rows) == before:
            break
    result = sorted([dict(code=k, name=v) for k, v in rows.items()], key=lambda x: x["name"])
    if not result:
        raise HTTPException(502, "No supported banks returned.")
    _directory.update(rows=result, expires=time.monotonic()+3600, mode=payout_mode())
    return result


class Details(BaseModel):
    bank: str = Field(pattern=r"^[0-9]{2,12}$")
    number: str = Field(pattern=r"^[0-9]{10}$")


class Confirm(Details):
    proof: str
    password: SecretStr
    consent: bool


def proof(uid, details, name, stamp):
    value = f"{uid}:{details.bank}:{details.number}:{name}:{stamp}"
    return str(stamp) + "." + hmac.new(key().encode(), value.encode(), hashlib.sha256).hexdigest()


async def lookup(user, details):
    bank = next((x["name"] for x in await banks(user) if x["code"] == details.bank), None)
    if not bank:
        raise HTTPException(422, "Select a supported bank.")
    data = (await pay("bank/resolve", params={"bank_code": details.bank, "account_number": details.number}))["data"]
    name = data.get("account_name") if isinstance(data, dict) else None
    name = name.strip() if isinstance(name, str) else ""
    if not isinstance(data, dict) or not name or len(name) > 200:
        logger.warning("Paystack payout operation=bank/resolve failure=invalid_account_payload")
        raise HTTPException(502, {"code": "payout_resolve_response"})
    if data.get("account_number") != details.number:
        logger.warning("Paystack payout operation=bank/resolve failure=account_mismatch")
        raise HTTPException(422, "Account not resolved.")
    return bank, name


@router.post("/resolve")
async def resolve(body: Details, user=Depends(provider)):
    limit(user.id)
    bank, name = await lookup(user, body)
    return dict(bank=bank, name=name, proof=proof(user.id, body, name, int(time.time())))


def masked(d):
    return dict(bank=d.bank, name=d.name, last4=d.last4, version=d.version) if d else None


@router.put("/account")
async def save(body: Confirm, user=Depends(provider), db=Depends(get_db)):
    limit(user.id)
    if not body.consent:
        raise ForbiddenError("Confirm the destination and consent before saving.")
    if not user.password_hash:
        raise ForbiddenError("This account has no Fanecto password. Contact support to set up secure reauthentication.")
    stamp = body.proof.partition(".")[0]
    if not re.fullmatch("[0-9]{10}", stamp) or not 0 <= time.time()-int(stamp) < 300:
        raise HTTPException(409, "Account details changed or expired. Verify again.")
    if not verify_password(body.password.get_secret_value(), user.password_hash):
        raise ForbiddenError("Incorrect Fanecto password. Try again.")
    bank, name = await lookup(user, body)
    if not hmac.compare_digest(body.proof.encode(), proof(user.id, body, name, stamp).encode()):
        raise HTTPException(409, "Account details changed or expired. Verify again.")
    data = (await pay("transferrecipient", dict(type="nuban", currency="NGN", name=name,
                                                account_number=body.number, bank_code=body.bank)))["data"]
    details = data.get("details") if isinstance(data, dict) else None
    if (not isinstance(details, dict) or data.get("domain") != payout_mode()
            or data.get("active") is not True or not isinstance(data.get("recipient_code"), str)
            or not data["recipient_code"].startswith("RCP_") or len(data["recipient_code"]) > 128
            or details.get("account_number") != body.number or details.get("bank_code") != body.bank):
        raise HTTPException(409, "Recipient did not match the confirmed account.")
    D = destination_model()
    d = await db.get(D, user.id, with_for_update=True)
    if not d:
        d = D(uid=user.id)
        db.add(d)
    d.bank, d.name, d.last4 = bank, name, body.number[-4:]
    d.version, d.recipient, d.confirmed = uuid.uuid4().hex, data["recipient_code"], now()
    db.add(Notification(user_id=user.id, title=("Test payout account updated" if payout_mode() == "test" else "Payout account updated"), body=f"{bank} ending {d.last4}"))
    await db.flush()
    return masked(d)


def receipt(t):
    return dict(reference=t.ref, amount=t.amount, kind=t.kind, status=t.status,
                created=t.created, last4=t.last4, payment=t.payment)


async def _unrefunded_payment_ids(db, payment_ids: list[str]) -> set[str]:
    if not payment_ids:
        return set()
    blocked = set(
        await db.scalars(
            select(Refund.payment_id).where(
                Refund.payment_id.in_(payment_ids),
                Refund.status.not_in(["failed", "cancelled"]),
            )
        )
    )
    return {pid for pid in payment_ids if pid not in blocked}


async def agent_earnings_ledger(db, user) -> dict:
    """Commission and pending payout rows for the signed-in provider.

    Existing `/payouts/me` fields stay unchanged. Agents receive the extra
    ledger; other provider roles get empty commission lists and payout totals
    derived from their own transfer history.
    """
    empty = dict(
        pending_payouts=[],
        commission_ledger=[],
        total_commission_earned=0,
        pending_payout_total=0,
        paid_out_total=0,
    )
    T = transfer_model()
    transfers = list(await db.scalars(select(T).where(T.uid == user.id)))
    paid_out_total = sum(t.amount for t in transfers if t.status == "success")
    empty["paid_out_total"] = paid_out_total
    if user.role != "agent":
        pending = [
            dict(
                amount=t.amount,
                status=t.status,
                reference=t.ref,
                payment_id=t.payment,
                rental_id=None,
                property_id=None,
                property_title=None,
                created_at=t.created,
            )
            for t in transfers
            if t.status != "success"
        ]
        empty["pending_payouts"] = pending
        empty["pending_payout_total"] = sum(item["amount"] for item in pending)
        return empty

    rents = list(
        await db.scalars(
            select(RentPaymentRequest)
            .where(
                RentPaymentRequest.management_agent_id == user.id,
                RentPaymentRequest.status == "paid",
                RentPaymentRequest.payment_id.is_not(None),
            )
            .order_by(RentPaymentRequest.created_at.desc())
        )
    )
    payment_ids = [rent.payment_id for rent in rents if rent.payment_id]
    payments = {
        payment.id: payment
        for payment in (
            await db.scalars(select(Payment).where(Payment.id.in_(payment_ids)))
        ).all()
    } if payment_ids else {}
    live_ids = await _unrefunded_payment_ids(db, payment_ids)
    property_ids = {rent.property_id for rent in rents if rent.property_id}
    properties = {
        prop.id: prop
        for prop in (
            await db.scalars(select(Property).where(Property.id.in_(property_ids)))
        ).all()
    } if property_ids else {}
    transfers_by_payment = {}
    for transfer in transfers:
        transfers_by_payment.setdefault(transfer.payment, transfer)

    ledger = []
    pending = []
    total_earned = 0
    pending_total = 0
    for rent in rents:
        payment = payments.get(rent.payment_id)
        if not payment or payment.id not in live_ids or payment.status != "captured":
            continue
        commission = rent.management_commission
        if commission is None:
            commission = payment.management_commission or 0
        transfer = transfers_by_payment.get(payment.id)
        if transfer and transfer.status == "success":
            status = "paid"
        elif transfer:
            status = transfer.status
        else:
            status = "awaiting_approval"
        prop = properties.get(rent.property_id)
        item = dict(
            rental_id=rent.id,
            payment_id=payment.id,
            property_id=rent.property_id,
            property_title=rent.property_title or (prop.title if prop else None),
            rent_amount=rent.annual_rent,
            agent_commission=commission,
            status=status,
            created_at=rent.created_at,
        )
        ledger.append(item)
        total_earned += commission
        if status != "paid":
            pending_item = dict(
                amount=commission,
                status=status,
                reference=transfer.ref if transfer else payment.provider_reference,
                payment_id=payment.id,
                rental_id=rent.id,
                property_id=rent.property_id,
                property_title=item["property_title"],
                created_at=rent.paid_at or rent.created_at,
            )
            pending.append(pending_item)
            pending_total += commission
    return dict(
        pending_payouts=pending,
        commission_ledger=ledger,
        total_commission_earned=total_earned,
        pending_payout_total=pending_total,
        paid_out_total=paid_out_total,
    )


@router.get("/me")
async def mine(user=Depends(provider), db=Depends(get_db)):
    T, D = transfer_model(), destination_model()
    rows = await db.scalars(select(T).where(T.uid == user.id).order_by(T.created.desc()))
    payload = dict(mode=payout_mode(), account=masked(await db.get(D, user.id)), history=[receipt(t) for t in rows])
    payload.update(await agent_earnings_ledger(db, user))
    return payload


async def eligible(db, p):
    if not p or p.provider not in payment_providers() or p.currency != "NGN" or p.status != "captured":
        return
    if await db.scalar(select(Refund.id).where(Refund.payment_id == p.id, Refund.status.not_in(["failed","cancelled"]))):
        return
    if p.kind == "rental":
        rent = await db.scalar(select(RentPaymentRequest).where(RentPaymentRequest.payment_id == p.id))
        if not rent or rent.status != "paid" or not rent.accepted_at or rent.total_payable != p.amount:
            return
        amount = p.amount - rent.deposit - p.fanecto_fee
        if not 0 < amount <= rent.annual_rent:
            return
        ids = list(dict.fromkeys(x for x in [p.rental_owner_id, p.rental_agent_id] if x))
    elif p.kind == "inspection":
        job = await db.get(Inspection, p.inspection_id)
        quote = await db.scalar(select(InspectionQuote).where(InspectionQuote.payment_id == p.id))
        if (not job or job.payout_status != "eligible" or job.report_status != "ready"
                or job.status != "report_ready" or not quote or quote.status != "paid" or quote.inspection_id != job.id
                or not 0 < p.inspector_share <= p.amount or p.inspector_share != quote.inspector_share):
            return
        ids, amount = [job.inspector_id], p.inspector_share
    else:
        return
    if not ids:
        return
    people = []
    for uid in ids:
        u = await db.get(User, uid)
        if not u or u.account_status != "active" or u.role not in roles:
            return
        if p.kind == "inspection" and u.role != "inspector":
            return
        if p.kind == "rental" and (u.role == "inspector" or (len(ids)==2 and u.role != ("landlord" if uid==ids[0] else "agent"))):
            return
        if u.role == "landlord":
            from app.services.rental_safety import standing, history
            if standing(await history(db, uid))["status"] != "active":
                return
        if payout_mode() == "live" and u.verification_status != "verified":
            return
        d = await db.get(destination_model(), uid)
        people.append(dict(uid=uid, role=u.role, profile=u.display_name, account=masked(d),
                           mismatch=bool(d and d.name.casefold() != u.display_name.casefold())))
    return dict(payment=p.id, kind=p.kind, amount=amount, people=people, commission=p.management_commission)


@router.get("/review")
async def review(user=Depends(admin), db=Depends(get_db)):
    items = []
    T = transfer_model()
    payments = await db.scalars(select(Payment).where(Payment.provider.in_(payment_providers()),
        Payment.status=="captured", ~Payment.id.in_(select(T.payment))))
    for p in payments:
        item = await eligible(db, p)
        if item:
            items.append(item)
    rows = await db.scalars(select(T).order_by(T.created.desc()))
    refunds = await db.execute(select(Refund, Payment).join(Payment, Payment.id == Refund.payment_id)
        .where(Payment.provider.in_(payment_providers()), Refund.status.in_(["initiated", "processing", "needs-attention", "failed"]))
        .order_by(Refund.created_at.desc()))
    from app.services.admin_display import naira, short_name, user_card, user_name

    refund_rows = list(refunds)
    history_rows = list(rows)
    payment_ids = {item["payment"] for item in items}
    payments_by_id = {}
    if payment_ids:
        payments_by_id = {
            payment.id: payment
            for payment in (await db.scalars(select(Payment).where(Payment.id.in_(payment_ids)))).all()
        }
    user_ids = {p.payer_id for _, p in refund_rows}
    user_ids.update(t.uid for t in history_rows)
    for item in items:
        payment = payments_by_id.get(item["payment"])
        if payment:
            user_ids.add(payment.payer_id)
            item["payer_id"] = payment.payer_id
    people = {}
    if user_ids:
        people = {u.id: u for u in (await db.scalars(select(User).where(User.id.in_(user_ids)))).all()}
    for item in items:
        payer = people.get(item.get("payer_id"))
        item["payer"] = user_card(payer, item.get("payer_id"))
        item["title"] = f"{naira(item['amount'])} {item['kind']} payout"
        item["subtitle"] = user_name(payer) if payer else None
    history = []
    for t in history_rows:
        row = receipt(t)
        recipient = people.get(t.uid)
        row["recipient"] = user_card(recipient, t.uid)
        row["title"] = f"{naira(t.amount)} to {short_name(recipient)}"
        history.append(row)
    refund_payload = []
    for r, p in refund_rows:
        payer = people.get(p.payer_id)
        refund_payload.append(dict(
            id=r.id, payment=p.id, reference=p.provider_reference,
            amount=r.amount, status=r.status, reason=r.reason,
            payer=user_card(payer, p.payer_id),
            title=f"{naira(r.amount)} refund to {short_name(payer)}",
            subtitle=user_name(payer),
        ))
    return dict(mode=payout_mode(), items=items, history=history, refunds=refund_payload)


class Approval(BaseModel):
    versions: list[str]
    commission: int | None = Field(default=None, ge=0, strict=True)
    reviewed: bool


@router.post("/review/{pid}")
async def approve(pid: str, body: Approval, user=Depends(admin), db=Depends(get_db)):
    T, D = transfer_model(), destination_model()
    p = await db.get(Payment, pid, with_for_update=True)
    item = await eligible(db, p)
    if not item or not body.reviewed or await db.scalar(select(T.ref).where(T.payment == pid)):
        raise HTTPException(409, "Already approved or no longer eligible.")
    people = item["people"]
    if any(not x["account"] for x in people) or body.versions != [x["account"]["version"] for x in people]:
        raise HTTPException(409, "Refresh and review the payout accounts.")
    amounts = [item["amount"]]
    if len(people) == 2:
        if p.management_commission is not None and body.commission != p.management_commission:
            raise HTTPException(422, "Commission must match the frozen management agreement.")
        if body.commission is None or body.commission >= item["amount"]:
            raise HTTPException(422, "Confirm the agreed agent commission in naira.")
        amounts = [item["amount"] - body.commission, body.commission]
    for person, amount in zip(people, amounts):
        if amount:
            d = await db.get(D, person["uid"], with_for_update=True)
            if d.version != person["account"]["version"]:
                raise HTTPException(409, "Account changed.")
            db.add(T(payment=pid, uid=d.uid, amount=amount, kind=p.kind, recipient=d.recipient,
                            destination=d.version, last4=d.last4, admin=user.id))
    try:
        await db.flush()
    except IntegrityError:
        raise HTTPException(409, "Already approved.") from None
    return {"approved": True}


@router.post("/send/{ref}")
async def send(ref: str, user=Depends(admin), db=Depends(get_db)):
    T, D = transfer_model(), destination_model()
    t = await db.get(T, ref)
    if not t or t.status != "approved":
        raise HTTPException(409, "Already submitted or unavailable.")
    d = await db.get(D, t.uid, with_for_update=True)
    if not d or d.version != t.destination or not await eligible(db, await db.get(Payment, t.payment)):
        raise HTTPException(409, "Eligibility or account changed. Manual review required.")
    result = await db.execute(update(T).where(T.ref==ref, T.status=="approved").values(status="processing"))
    if result.rowcount != 1:
        raise HTTPException(409, "Already submitted.")
    await db.commit()  # Durable claim before contacting the provider. Never retry blindly.
    data = (await pay("transfer", dict(source="balance", amount=t.amount*100, currency="NGN",
                               reference=t.ref, recipient=t.recipient, reason="Fanecto " + payout_mode() + " payout")))["data"]
    # Never report a successful transfer until verified. OTP, if enabled, must
    # be approved by the business owner through Paystack, not bypassed.
    return {**receipt(t), "requires_otp": data.get("status") == "otp"}


@router.post("/verify/{ref}")
async def verify(ref: str, user=Depends(admin), db=Depends(get_db)):
    return await reconcile(db, ref)


async def reconcile(db, ref):
    t = await db.get(transfer_model(), ref, with_for_update=True)
    if not t or t.status not in ("processing", "success"):
        raise HTTPException(409, "Transfer not submitted.")
    data = (await pay("transfer/verify/" + t.ref))["data"]
    recipient = data.get("recipient")
    code = recipient.get("recipient_code") if isinstance(recipient, dict) else recipient
    if (data.get("domain") != payout_mode() or data.get("reference") != t.ref or code != t.recipient
            or data.get("currency") != "NGN" or data.get("amount") != t.amount*100):
        raise HTTPException(409, "Transfer details did not match.")
    status = data.get("status")
    if status in ("success","failed","reversed") and status != t.status:
        if t.status == "success" and status != "reversed":
            raise HTTPException(409, "Unexpected status.")
        t.status = status
        if t.kind == "inspection":
            p = await db.get(Payment, t.payment)
            job = await db.get(Inspection, p.inspection_id) if p else None
            if job:
                job.payout_status = "paid" if status == "success" else "failed"
        label = "Test payout" if payout_mode() == "test" else "Payout"
        db.add(Notification(user_id=t.uid, title=label + " " + status,
                            body=f"NGN {t.amount:,} · {t.ref}"))
    return receipt(t)

async def handle_transfer_event(db, event):
    if event.get("event") not in {"transfer.success", "transfer.failed", "transfer.reversed"}:
        return
    ref = (event.get("data") or {}).get("reference")
    if isinstance(ref, str) and re.fullmatch("fan-[a-f0-9]{32}", ref):
        t = await db.get(transfer_model(), ref)
        if t and t.status in ("processing", "success"):
            await reconcile(db, ref)


@router.post("/webhook")
async def webhook(request: Request, db=Depends(get_db)):
    raw = await request.body()
    expected = hmac.new(key().encode(), raw, hashlib.sha512).hexdigest()
    if not hmac.compare_digest(expected.encode(), request.headers.get("x-paystack-signature", "").encode()):
        raise HTTPException(403, "Invalid signature")
    event = await request.json()
    if event.get("event") == "charge.success":
        from app.api.v1.endpoints.payments import rent_webhook
        return await rent_webhook(request, db)
    await handle_transfer_event(db, event)
    return {"received": True}


async def refund_transaction(db, rid):
    r = await db.get(Refund, rid, with_for_update=True)
    p = await db.get(Payment, r.payment_id, with_for_update=True) if r else None
    if (not r or not p or p.provider not in payment_providers()
            or p.status not in ("refund_pending", "review_required", "refunded")
            or r.amount != p.amount or r.amount <= 0 or p.currency != "NGN"):
        raise HTTPException(409, "Refund is not eligible")
    T = transfer_model()
    if await db.scalar(select(Refund.id).where(Refund.payment_id == p.id, Refund.id != r.id,
            Refund.status.in_(["processing", "needs-attention", "processed"])).limit(1)):
        raise HTTPException(409, "Another refund is already in progress or processed")
    if await db.scalar(select(T.ref).where(T.payment == p.id)):
        raise HTTPException(409, "Payout already approved; manual reconciliation required")
    return r, p


async def confirm_refund_status(db, r, p, status):
    r.status = status
    if status == "processed":
        p.status = "refunded"
    if p.inspection_id:
        job = await db.get(Inspection, p.inspection_id)
        if job and job.status in {"access_declined", "cancelled"}:
            job.refund_status = {"processed": "refunded", "needs-attention": "under_review", "processing": "under_review"}.get(status, status)
    if status == "processed":
        db.add(Notification(user_id=p.payer_id, title="Refund processed",
                            body="Refund confirmed by the payment provider.", kind="payment", link="/payments"))


async def transaction_id(p):
    data = (await pay("transaction/verify/" + p.provider_reference))["data"]
    if (data.get("domain") != payout_mode() or data.get("reference") != p.provider_reference
            or data.get("amount") != p.amount*100 or data.get("currency") != p.currency or not data.get("id")):
        raise HTTPException(409, "Original transaction details did not match")
    return data["id"]


@router.post("/refunds/{rid}/send")
async def send_refund(rid: str, user=Depends(admin), db=Depends(get_db)):
    r, p = await refund_transaction(db, rid)
    if r.status != "initiated":
        raise HTTPException(409, "Refund already submitted; verify instead")
    if p.provider == "mock":
        await confirm_refund_status(db, r, p, "processed")
        return {"status": r.status}
    tx = await transaction_id(p)
    if not tx:
        raise HTTPException(409, "Transaction unavailable")
    r.status = "processing"
    await db.commit()  # Do not retry blindly after an uncertain provider response.
    await pay("refund", dict(transaction=p.provider_reference, currency="NGN",
                              amount=r.amount*100, reference="fan-refund-" + r.id))
    return {"status": "processing"}


@router.post("/refunds/{rid}/verify")
async def verify_refund(rid: str, user=Depends(admin), db=Depends(get_db)):
    r, p = await refund_transaction(db, rid)
    if r.status == "processed":
        return {"status": r.status}
    if p.provider == "mock" or r.status not in {"processing", "needs-attention", "failed"}:
        raise HTTPException(409, "Refund not yet submitted")
    tx = await transaction_id(p)
    records = (await pay("refund", params={"reference": "fan-refund-" + r.id}))["data"]
    if not isinstance(records, list) or len(records) != 1:
        raise HTTPException(409, "Refund not confirmed; reconcile in Paystack before retrying")
    data = records[0]
    if (data.get("reference") != "fan-refund-" + r.id or data.get("transaction") != tx or data.get("domain") != payout_mode()
            or data.get("currency") != "NGN" or data.get("amount") != r.amount*100
            or data.get("status") not in {"pending", "processing", "needs-attention", "failed", "processed"}):
        raise HTTPException(409, "Refund details did not match")
    status = "processing" if data["status"] == "pending" else data["status"]
    await confirm_refund_status(db, r, p, status)
    return {"status": r.status}
