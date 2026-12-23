from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.exceptions import NotFoundError
from app.database.session import get_db
from app.models.platform import Notification
from app.models.user import User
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
