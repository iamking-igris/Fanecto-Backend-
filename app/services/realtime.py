"""In-process live updates for authenticated browser WebSocket clients.

REST handlers queue events on the request session and this module broadcasts
them only after the transaction commits. A missing or dead socket never
raises into the HTTP path.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any, Iterable

from fastapi import WebSocket
from sqlalchemy import event, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.models.platform import Notification, SupportTicket
from app.models.ops import Dispute
from app.models.user import User

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 20
MAX_SOCKETS_PER_USER = 8


class ConnectionManager:
    """Maps each user id to the set of live sockets for that account."""

    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def connect(self, user_id: str, websocket: WebSocket) -> bool:
        async with self._lock:
            sockets = self._connections[user_id]
            if len(sockets) >= MAX_SOCKETS_PER_USER:
                return False
            sockets.add(websocket)
            return True

    async def disconnect(self, user_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            sockets = self._connections.get(user_id)
            if not sockets:
                return
            sockets.discard(websocket)
            if not sockets:
                self._connections.pop(user_id, None)

    def connected_user_ids(self) -> set[str]:
        return set(self._connections)

    async def notify_users(
        self,
        user_ids: Iterable[str],
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Send one event to every live socket for the given users.

        Failures are swallowed so a disconnected client cannot break a REST
        mutation. Dead sockets are dropped from the map.
        """
        message = {"type": event_type, "payload": payload or {}}
        targets = {uid for uid in user_ids if uid}
        if not targets:
            return
        stale: list[tuple[str, WebSocket]] = []
        async with self._lock:
            snapshot = [
                (uid, websocket)
                for uid in targets
                for websocket in list(self._connections.get(uid, ()))
            ]
        for uid, websocket in snapshot:
            try:
                await websocket.send_json(message)
            except Exception:
                stale.append((uid, websocket))
        for uid, websocket in stale:
            await self.disconnect(user_id=uid, websocket=websocket)
            try:
                await websocket.close()
            except Exception:
                pass


manager = ConnectionManager()


async def notify_users(
    user_ids: Iterable[str],
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> None:
    try:
        await manager.notify_users(user_ids, event_type, payload)
    except Exception:
        logger.exception("Live notify failed for event_type=%s", event_type)


def queue_event(
    db: AsyncSession,
    user_ids: Iterable[str],
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> None:
    """Record an event to broadcast after the current transaction commits."""
    ids = [uid for uid in dict.fromkeys(user_ids) if uid]
    if not ids:
        return
    pending = db.info.setdefault("realtime_events", [])
    pending.append({"user_ids": ids, "type": event_type, "payload": payload or {}})
    badge_users = db.info.setdefault("realtime_badge_users", set())
    badge_users.update(ids)


def queue_badge_refresh(db: AsyncSession, user_ids: Iterable[str]) -> None:
    ids = [uid for uid in dict.fromkeys(user_ids) if uid]
    if not ids:
        return
    badge_users = db.info.setdefault("realtime_badge_users", set())
    badge_users.update(ids)


@event.listens_for(Session, "before_flush")
def _capture_notification_changes(session: Session, _flush_context, _instances) -> None:
    # Admin queues are shared: a decision by one admin must clear the
    # badge for every connected admin, not just the affected user.
    for obj in session.new.union(session.dirty).union(session.deleted):
        field = (
            "status" if isinstance(obj, (Dispute, SupportTicket))
            else "verification_status" if isinstance(obj, User) else None
        )
        if field and (
            obj in session.new or obj in session.deleted
            or inspect(obj).attrs[field].history.has_changes()
        ):
            session.info["realtime_admin_badges"] = True
            break
    session.info["_realtime_new_notifications"] = [
        obj for obj in session.new if isinstance(obj, Notification)
    ]
    session.info["_realtime_dirty_notifications"] = [
        obj
        for obj in session.dirty
        if isinstance(obj, Notification) and session.is_modified(obj, include_collections=False)
    ]


@event.listens_for(Session, "after_flush")
def _queue_notification_events(session: Session, _flush_context) -> None:
    pending = session.info.setdefault("realtime_events", [])
    badge_users = session.info.setdefault("realtime_badge_users", set())
    for obj in session.info.pop("_realtime_new_notifications", []):
        if obj.user_id:
            pending.append(
                {
                    "user_ids": [obj.user_id],
                    "type": "notification.created",
                    "payload": {
                        "id": obj.id,
                        "kind": obj.kind,
                        "title": obj.title,
                        "link": obj.link,
                        "read": bool(obj.read),
                    },
                }
            )
            badge_users.add(obj.user_id)
    for obj in session.info.pop("_realtime_dirty_notifications", []):
        if obj.user_id:
            pending.append(
                {
                    "user_ids": [obj.user_id],
                    "type": "notification.updated",
                    "payload": {
                        "id": obj.id,
                        "kind": obj.kind,
                        "read": bool(obj.read),
                    },
                }
            )
            badge_users.add(obj.user_id)


async def flush_session_events(db: AsyncSession) -> None:
    """Broadcast queued events and refreshed badge counts. Never raises."""
    events = db.info.pop("realtime_events", [])
    badge_users = set(db.info.pop("realtime_badge_users", set()) or [])
    refresh_admins = db.info.pop("realtime_admin_badges", False)
    try:
        for item in events:
            await notify_users(item["user_ids"], item["type"], item.get("payload"))
            badge_users.update(item["user_ids"])
        if not badge_users and not refresh_admins:
            return
        from app.database.session import get_session_factory
        from app.services.badges import badge_summary

        factory = get_session_factory()
        async with factory() as session:
            if refresh_admins:
                connected = manager.connected_user_ids()
                if connected:
                    badge_users.update(await session.scalars(
                        select(User.id).where(User.role == "admin", User.id.in_(connected))
                    ))
            for user_id in badge_users:
                user = await session.get(User, user_id)
                if user is None:
                    continue
                counts = await badge_summary(session, user)
                await notify_users([user_id], "badges.updated", counts)
    except Exception:
        logger.exception("Failed to flush live events after commit")


def discard_session_events(db: AsyncSession) -> None:
    db.info.pop("realtime_events", None)
    db.info.pop("realtime_badge_users", None)
    db.info.pop("realtime_admin_badges", None)
