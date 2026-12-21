"""Isolated Paystack sandbox. No live disbursement path."""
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
from app.core.security import verify_password
from app.database.base import Base
from app.database.session import get_db
from app.models import User, Payment, Refund, RentPaymentRequest, Inspection, InspectionQuote, Notification

router = APIRouter(prefix="/payouts", tags=["Sandbox payouts"])
class RedactResolve(logging.Filter):
    def filter(self, record):
        return "/bank/resolve?" not in record.getMessage()


logging.getLogger("httpx").addFilter(RedactResolve())
roles = {"landlord", "agent", "inspector"}


def now():
    return datetime.now(timezone.utc)


class Destination(Base):
    __tablename__ = "sandbox_destinations"
    uid = Column(String(36), primary_key=True)
    bank = Column(String(160), nullable=False)
    last4 = Column(String(4), nullable=False)
    name = Column(String(200), nullable=False)
    recipient = Column(String(128), nullable=False)
    version = Column(String(32), nullable=False)
    confirmed = Column(DateTime(timezone=True), default=now, nullable=False)


class Transfer(Base):
    __tablename__ = "sandbox_transfers"
    __table_args__ = (UniqueConstraint("payment", "uid"),)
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


def key():
    s = get_settings()
    if s.is_production or not s.payout_test_enabled or not s.payment_secret_key.startswith("sk_test_"):
        raise HTTPException(503, "Test payouts are disabled. Configure a staging test key.")
    return s.payment_secret_key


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


async def pay(path, payload=None, params=None):
    secret = key()
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.request("POST" if payload else "GET", "https://api.paystack.co/" + path,
                                     headers={"Authorization": "Bearer " + secret}, json=payload, params=params)
            result = r.json()
            if r.is_success and result.get("status") is True and result.get("data") is not None:
                return result
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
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
    if _directory.get("expires", 0) > time.monotonic():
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
    _directory.update(rows=result, expires=time.monotonic()+3600)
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
    limit(user.id)
    bank = next((x["name"] for x in await banks(user) if x["code"] == details.bank), None)
    if not bank:
        raise HTTPException(422, "Select a supported bank.")
    data = (await pay("bank/resolve", params={"bank_code": details.bank, "account_number": details.number}))["data"]
    name = (data.get("account_name") or "").strip()
    if not name or data.get("account_number") != details.number:
        raise HTTPException(422, "Account not resolved.")
    return bank, name


@router.post("/resolve")
async def resolve(body: Details, user=Depends(provider)):
    bank, name = await lookup(user, body)
    return dict(bank=bank, name=name, proof=proof(user.id, body, name, int(time.time())))


def masked(d):
    return dict(bank=d.bank, name=d.name, last4=d.last4, version=d.version) if d else None


@router.put("/account")
async def save(body: Confirm, user=Depends(provider), db=Depends(get_db)):
    if not body.consent or not user.password_hash:
        raise HTTPException(403, "Consent and a password-enabled account are required.")
    bank, name = await lookup(user, body)
    stamp = body.proof.partition(".")[0]
    if not re.fullmatch("[0-9]{10}", stamp) or not 0 <= time.time()-int(stamp) < 300 or not hmac.compare_digest(
            body.proof.encode(), proof(user.id, body, name, stamp).encode()):
        raise HTTPException(409, "Account details changed or expired. Verify again.")
    if not verify_password(body.password.get_secret_value(), user.password_hash):
        raise HTTPException(403, "Reauthentication failed.")
    data = (await pay("transferrecipient", dict(type="nuban", currency="NGN", name=name,
                                                account_number=body.number, bank_code=body.bank)))["data"]
    details = data.get("details") or {}
    if (data.get("domain") != "test" or not data.get("active") or not data.get("recipient_code")
            or details.get("account_number") != body.number or details.get("bank_code") != body.bank):
        raise HTTPException(409, "Recipient did not match the confirmed account.")
    d = await db.get(Destination, user.id, with_for_update=True)
    if not d:
        d = Destination(uid=user.id)
        db.add(d)
    d.bank, d.name, d.last4 = bank, name, body.number[-4:]
    d.version, d.recipient, d.confirmed = uuid.uuid4().hex, data["recipient_code"], now()
    db.add(Notification(user_id=user.id, title="Test payout account updated", body=f"{bank} ending {d.last4}"))
    await db.flush()
    return masked(d)


def receipt(t):
    return dict(reference=t.ref, amount=t.amount, kind=t.kind, status=t.status,
                created=t.created, last4=t.last4, payment=t.payment)


@router.get("/me")
async def mine(user=Depends(provider), db=Depends(get_db)):
    rows = await db.scalars(select(Transfer).where(Transfer.uid == user.id).order_by(Transfer.created.desc()))
    return dict(account=masked(await db.get(Destination, user.id)), history=[receipt(t) for t in rows])


async def eligible(db, p):
    if not p or p.provider not in ("mock", "paystack_test") or p.currency != "NGN" or p.status != "captured":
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
        d = await db.get(Destination, uid)
        people.append(dict(uid=uid, role=u.role, profile=u.display_name, account=masked(d),
                           mismatch=bool(d and d.name.casefold() != u.display_name.casefold())))
    return dict(payment=p.id, kind=p.kind, amount=amount, people=people)


@router.get("/review")
async def review(user=Depends(admin), db=Depends(get_db)):
    items = []
    payments = await db.scalars(select(Payment).where(Payment.provider.in_(["mock","paystack_test"]),
        Payment.status=="captured", ~Payment.id.in_(select(Transfer.payment))))
    for p in payments:
        item = await eligible(db, p)
        if item:
            items.append(item)
    rows = await db.scalars(select(Transfer).order_by(Transfer.created.desc()))
    return dict(items=items, history=[receipt(t) for t in rows])


class Approval(BaseModel):
    versions: list[str]
    commission: int | None = Field(default=None, ge=0, strict=True)
    reviewed: bool


@router.post("/review/{pid}")
async def approve(pid: str, body: Approval, user=Depends(admin), db=Depends(get_db)):
    p = await db.get(Payment, pid, with_for_update=True)
    item = await eligible(db, p)
    if not item or not body.reviewed or await db.scalar(select(Transfer.ref).where(Transfer.payment == pid)):
        raise HTTPException(409, "Already approved or no longer eligible.")
    people = item["people"]
    if any(not x["account"] for x in people) or body.versions != [x["account"]["version"] for x in people]:
        raise HTTPException(409, "Refresh and review the payout accounts.")
    amounts = [item["amount"]]
    if len(people) == 2:
        if body.commission is None or body.commission >= item["amount"]:
            raise HTTPException(422, "Confirm the agreed agent commission in naira.")
        amounts = [item["amount"] - body.commission, body.commission]
    for person, amount in zip(people, amounts):
        if amount:
            d = await db.get(Destination, person["uid"])
            if d.version != person["account"]["version"]:
                raise HTTPException(409, "Account changed.")
            db.add(Transfer(payment=pid, uid=d.uid, amount=amount, kind=p.kind, recipient=d.recipient,
                            destination=d.version, last4=d.last4, admin=user.id))
    try:
        await db.flush()
    except IntegrityError:
        raise HTTPException(409, "Already approved.") from None
    return {"approved": True}


@router.post("/send/{ref}")
async def send(ref: str, user=Depends(admin), db=Depends(get_db)):
    t = await db.get(Transfer, ref)
    if not t or t.status != "approved":
        raise HTTPException(409, "Already submitted or unavailable.")
    d = await db.get(Destination, t.uid, with_for_update=True)
    if not d or d.version != t.destination or not await eligible(db, await db.get(Payment, t.payment)):
        raise HTTPException(409, "Eligibility or account changed. Manual review required.")
    result = await db.execute(update(Transfer).where(Transfer.ref==ref, Transfer.status=="approved").values(status="processing"))
    if result.rowcount != 1:
        raise HTTPException(409, "Already submitted.")
    await db.commit()  # Durable claim before contacting the provider. Never retry blindly.
    await pay("transfer", dict(source="balance", amount=t.amount*100, currency="NGN",
                               reference=t.ref, recipient=t.recipient, reason="Fanecto sandbox payout"))
    return receipt(t)


@router.post("/verify/{ref}")
async def verify(ref: str, user=Depends(admin), db=Depends(get_db)):
    return await reconcile(db, ref)


async def reconcile(db, ref):
    t = await db.get(Transfer, ref, with_for_update=True)
    if not t or t.status not in ("processing", "success"):
        raise HTTPException(409, "Transfer not submitted.")
    data = (await pay("transfer/verify/" + t.ref))["data"]
    recipient = data.get("recipient")
    code = recipient.get("recipient_code") if isinstance(recipient, dict) else recipient
    if (data.get("domain") != "test" or data.get("reference") != t.ref or code != t.recipient
            or data.get("currency") != "NGN" or data.get("amount") != t.amount*100):
        raise HTTPException(409, "Transfer details did not match.")
    status = data.get("status")
    if status in ("success","failed","reversed") and status != t.status:
        if t.status == "success" and status != "reversed":
            raise HTTPException(409, "Unexpected status.")
        t.status = status
        db.add(Notification(user_id=t.uid, title="Test payout " + status,
                            body=f"NGN {t.amount:,} · {t.ref} · No real funds moved."))
    return receipt(t)

@router.post("/webhook")
async def webhook(request: Request, db=Depends(get_db)):
    raw = await request.body()
    expected = hmac.new(key().encode(), raw, hashlib.sha512).hexdigest()
    if not hmac.compare_digest(expected.encode(), request.headers.get("x-paystack-signature", "").encode()):
        raise HTTPException(403, "Invalid signature")
    event = await request.json()
    if event.get("event") in {"transfer.success", "transfer.failed", "transfer.reversed"}:
        ref = (event.get("data") or {}).get("reference")
        if isinstance(ref, str) and re.fullmatch("fan-[a-f0-9]{32}", ref):
            t = await db.get(Transfer, ref)
            if t and t.status in ("processing", "success"):
                await reconcile(db, ref)
    return {"received": True}
