"""Anonymous enquiry submission; admin-only reading and email delivery."""
from collections import deque
from datetime import datetime, timezone
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_roles
from app.core.exceptions import ConflictError, FanectoError, NotFoundError
from app.database.session import get_db
from app.integrations.email.factory import email_ready, get_email_provider
from app.integrations.email.resend import EmailProviderError
from app.integrations.email.templates import build_email
from app.models.contact import ContactEnquiry, ContactReply
from app.models.platform import AuditLog
from app.models.user import User
from app.services.email_delivery import origin

router = APIRouter(tags=["contact"])
_requests: dict[str, deque] = {}
WINDOW = 600
MAX_CLIENTS = 4096


def _allow_submission(request: Request) -> bool:
    stamp = monotonic()
    key = request.client.host if request.client else "unknown"
    if len(_requests) >= MAX_CLIENTS:
        for old in list(_requests):
            if _requests[old][-1] <= stamp - WINDOW:
                del _requests[old]
        if len(_requests) >= MAX_CLIENTS and key not in _requests:
            return False
    recent = _requests.setdefault(key, deque())
    while recent and recent[0] <= stamp - WINDOW:
        recent.popleft()
    if len(recent) >= 8:
        return False
    recent.append(stamp)
    return True


class ContactCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    name: str = Field(min_length=2, max_length=120)
    email: EmailStr = Field(max_length=320)
    topic: str = Field(min_length=3, max_length=180)
    message: str = Field(min_length=5, max_length=5000)

    @field_validator("name", "topic")
    @classmethod
    def single_line(cls, value: str):
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Enter a single line of text")
        return value


class ReplyCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    request_id: UUID
    body: str = Field(min_length=1, max_length=5000)


class EnquiryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    email: str
    topic: str
    message: str
    status: str
    created_at: datetime


class ReplyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    actor_id: str
    body: str
    status: str
    created_at: datetime
    sent_at: datetime | None


class EnquiryDetail(EnquiryOut):
    replies: list[ReplyOut]


class EnquiryList(BaseModel):
    items: list[EnquiryOut]
    total: int
    email_ready: bool


@router.post("/contact", status_code=201)
async def submit_contact(body: ContactCreate, request: Request, db: AsyncSession = Depends(get_db)):
    if not _allow_submission(request):
        raise FanectoError("Too many enquiries. Please try again later.", status_code=429)
    db.add(ContactEnquiry(id=str(uuid4()), name=body.name, email=str(body.email),
                          topic=body.topic, message=body.message, status="new",
                          created_at=datetime.now(timezone.utc)))
    await db.commit()
    return {"ok": True}


@router.get("/admin/contact", response_model=EnquiryList)
async def list_contact(
    response: Response,
    status: Literal["all", "new", "replied"] = "all",
    q: str = Query("", max_length=120),
    page: int = Query(0, ge=0, le=10000),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles("admin")),
):
    response.headers["Cache-Control"] = "private, no-store"
    filters = []
    if status != "all":
        filters.append(ContactEnquiry.status == status)
    if q.strip():
        term = q.strip()
        filters.append(or_(*(col.icontains(term, autoescape=True) for col in
                            (ContactEnquiry.name, ContactEnquiry.email, ContactEnquiry.topic))))
    total = await db.scalar(select(func.count()).select_from(ContactEnquiry).where(*filters))
    items = list(await db.scalars(select(ContactEnquiry).where(*filters)
                                 .order_by(ContactEnquiry.created_at.desc(), ContactEnquiry.id.desc())
                                 .offset(page * 25).limit(25)))
    return {"items": items, "total": total or 0, "email_ready": email_ready()}


@router.get("/admin/contact/{enquiry_id}", response_model=EnquiryDetail)
async def read_contact(enquiry_id: UUID, response: Response, db: AsyncSession = Depends(get_db),
                       admin: User = Depends(require_roles("admin"))):
    response.headers["Cache-Control"] = "private, no-store"
    row = await db.get(ContactEnquiry, str(enquiry_id))
    if row is None:
        raise NotFoundError("Enquiry not found")
    replies = list(await db.scalars(select(ContactReply).where(ContactReply.enquiry_id == row.id)
                                   .order_by(ContactReply.created_at, ContactReply.id)))
    return EnquiryDetail(**EnquiryOut.model_validate(row).model_dump(), replies=[ReplyOut.model_validate(r) for r in replies])


def _existing_reply(row: ContactReply, enquiry_id: str, body: ReplyCreate, admin: User):
    if row.enquiry_id != enquiry_id or row.body != body.body or row.actor_id != admin.id:
        raise ConflictError("Reply request ID already used")
    return row


@router.post("/admin/contact/{enquiry_id}/reply", response_model=ReplyOut)
async def reply_contact(enquiry_id: UUID, body: ReplyCreate, response: Response, db: AsyncSession = Depends(get_db),
                        admin: User = Depends(require_roles("admin"))):
    response.headers["Cache-Control"] = "private, no-store"
    identifier, request_id = str(enquiry_id), str(body.request_id)
    previous = await db.get(ContactReply, request_id)
    if previous:
        return _existing_reply(previous, identifier, body, admin)
    enquiry = await db.get(ContactEnquiry, identifier)
    if enquiry is None:
        raise NotFoundError("Enquiry not found")
    if not email_ready():
        raise FanectoError("Email delivery is not configured.", status_code=503)
    provider = get_email_provider()
    email = build_email(to=enquiry.email, subject="Re: " + enquiry.topic, body=body.body,
                        category="contact", site=origin(), first_name=enquiry.name,
                        idempotency_key="contact-reply/" + request_id)
    reply = ContactReply(id=request_id, enquiry_id=identifier, actor_id=admin.id,
                         body=body.body, status="sending", created_at=datetime.now(timezone.utc))
    db.add(reply)
    # Reserve the ID durably before contacting Resend; repeats never send twice.
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        previous = await db.get(ContactReply, request_id)
        if previous:
            return _existing_reply(previous, identifier, body, admin)
        raise
    try:
        await provider.send(email)
    except EmailProviderError as exc:
        # A rejected request is safe to correct and resend. Ambiguous provider
        # responses must be checked before an administrator sends a new reply.
        reply.status = "failed" if 400 <= exc.status_code < 500 and exc.status_code != 409 else "unknown"
    except (httpx.HTTPError, RuntimeError):
        reply.status = "unknown"
    else:
        reply.status = "sent"
        reply.sent_at = datetime.now(timezone.utc)
        enquiry.status = "replied"
    db.add(AuditLog(actor_id=admin.id, action="contact.reply." + reply.status,
                    target=identifier, reason="Reply ID: " + request_id))
    await db.commit()
    return reply
