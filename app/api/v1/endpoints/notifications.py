from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select, update, delete, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ConflictError, FanectoError
from app.database.session import get_db
from app.models.platform import Notification
from app.models.user import User
from app.models.push import PushSubscription, PushJob
from app.services import push_delivery as push
from app.services.badges import badge_summary
from app.services.realtime import queue_event
from app.services.rent_service import reminders

router = APIRouter(prefix="/notifications", tags=["notifications"])


class NotificationOut(BaseModel):
    id: str
    title: str
    body: str
    kind: str
    link: str | None
    read: bool
    created_at: object

    model_config = {"from_attributes": True}


@router.get("/summary")
async def notification_summary(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await badge_summary(db, user)


@router.get("", response_model=list[NotificationOut])
async def list_notifications(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await reminders(db, user.id)
    result = await db.execute(
        select(Notification)
        .where(Notification.user_id == user.id)
        .order_by(Notification.created_at.desc())
        .limit(100)
    )
    return list(result.scalars().all())


@router.post("/read-all")
async def mark_all_read(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await db.execute(
        update(Notification).where(Notification.user_id == user.id).values(read=True)
    )
    queue_event(db, [user.id], "notification.updated", {"read": True, "all": True})
    return {"ok": True}


@router.post("/{notification_id}/read", response_model=NotificationOut)
async def mark_read(
    notification_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Notification:
    notification = await db.get(Notification, notification_id)
    # 404 (not 403) for foreign ids so existence is not leaked.
    if not notification or notification.user_id != user.id:
        raise NotFoundError("Notification not found")
    notification.read = True
    await db.flush()
    return notification


# Per-device opt-in endpoints. Subscription endpoints and encryption keys are
# never returned in an API response.


class PushPreferences(BaseModel):
    messages: bool = True
    activity: bool = True
    announcements: bool = True


class PushKeys(BaseModel):
    p256dh: str = Field(max_length=128)
    auth: str = Field(max_length=64)


class PushSubscribe(PushPreferences):
    endpoint: str = Field(max_length=2048)
    keys: PushKeys


def ensure_push_ready():
    if not push.ready():
        raise FanectoError("Device notifications are not available yet", code="push_unavailable", status_code=503)


async def owned_device(db, user, device_id, *, lock=False):
    query = select(PushSubscription).where(PushSubscription.id == device_id, PushSubscription.user_id == user.id)
    if lock:
        query = query.with_for_update()
    row = await db.scalar(query)
    if row is None:
        raise NotFoundError("Device subscription not found")
    return row


@router.get("/push/config")
async def push_config(device_id: str | None = None, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    available = push.ready()
    device = None
    if available and device_id and len(device_id) <= 36:
        row = await db.scalar(select(PushSubscription).where(
            PushSubscription.id == device_id, PushSubscription.user_id == user.id,
            PushSubscription.auth_version == user.auth_version,
        ))
        if row is not None:
            device = push.device_dict(row)
    return {"available": available, "public_key": get_settings().push_vapid_public_key if available else None, "device": device}


@router.post("/push/subscribe")
async def push_subscribe(body: PushSubscribe, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    ensure_push_ready()
    push.validate_subscription(body.endpoint, body.keys.p256dh, body.keys.auth)
    await db.get(User, user.id, with_for_update=True, populate_existing=True)
    hashed = sha256(body.endpoint.encode()).hexdigest()
    row = await db.scalar(select(PushSubscription).where(PushSubscription.endpoint_hash == hashed).with_for_update())
    if row is not None and row.user_id != user.id:
        raise ConflictError("This browser subscription belongs to another account. Reset device notifications and try again.")
    if row is None:
        count = await db.scalar(select(func.count()).select_from(PushSubscription).where(PushSubscription.user_id == user.id))
        if count >= 20:
            raise FanectoError("Device limit reached. Disable notifications on another device first.", code="push_device_limit", status_code=409)
        row = PushSubscription(id=str(uuid4()), user_id=user.id, endpoint_hash=hashed,
                               endpoint=body.endpoint, p256dh=body.keys.p256dh, auth=body.keys.auth,
                               auth_version=user.auth_version, created_at=push.now())
        db.add(row)
    elif row.auth_version != user.auth_version or row.p256dh != body.keys.p256dh or row.auth != body.keys.auth:
        await db.execute(delete(PushJob).where(PushJob.subscription_id == row.id))
    row.auth_version = user.auth_version
    row.p256dh, row.auth = body.keys.p256dh, body.keys.auth
    row.messages, row.activity, row.announcements = body.messages, body.activity, body.announcements
    try:
        await db.flush()
    except IntegrityError:
        raise ConflictError("This browser subscription is already registered. Try again.") from None
    return push.device_dict(row)


@router.patch("/push/subscriptions/{device_id}")
async def push_preferences(device_id: str, body: PushPreferences, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    ensure_push_ready()
    row = await owned_device(db, user, device_id, lock=True)
    if row.auth_version != user.auth_version:
        raise ConflictError("Enable device notifications again.")
    row.messages, row.activity, row.announcements = body.messages, body.activity, body.announcements
    return push.device_dict(row)


@router.delete("/push/subscriptions/{device_id}")
async def push_unsubscribe(device_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    # Even when delivery is disabled, unsubscribe remains available if the
    # table is present. A missing foreign id is not disclosed.
    row = await owned_device(db, user, device_id, lock=True)
    await db.execute(delete(PushJob).where(PushJob.subscription_id == row.id))
    await db.delete(row)
    return {"ok": True}


@router.post("/push/subscriptions/{device_id}/test")
async def push_test(device_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    ensure_push_ready()
    row = await owned_device(db, user, device_id, lock=True)
    if row.auth_version != user.auth_version:
        raise ConflictError("Enable device notifications again.")
    stamp = push.now()
    if row.last_test_at and push.aware(row.last_test_at) + timedelta(seconds=60) > stamp:
        raise FanectoError("Wait one minute before sending another test.", code="rate_limited", status_code=429)
    row.last_test_at = stamp
    job = push.enqueue_for_device(db, row, "test", "Fanecto notifications are on",
                            "Your device is ready to receive Fanecto updates.", "/settings/notifications", "fanecto-test")
    return {"queued": True, "job_id": job.id}


@router.get("/push/subscriptions/{device_id}/test/{job_id}")
async def push_test_status(device_id: str, job_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    row = await owned_device(db, user, device_id)
    if row.auth_version != user.auth_version:
        raise ConflictError("Enable device notifications again.")
    job = await db.scalar(select(PushJob).where(
        PushJob.id == job_id, PushJob.subscription_id == row.id,
        PushJob.user_id == user.id, PushJob.category == "test",
    ))
    if job is None:
        raise NotFoundError("Test notification not found")
    return {"status": job.status, "attempts": job.attempts}
