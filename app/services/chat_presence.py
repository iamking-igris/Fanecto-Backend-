"""Ephemeral single-worker presence; only preferences and last seen are durable."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from time import monotonic

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import aliased

from app.models.messaging import ChatPresence, Conversation, ConversationParticipant
from app.models.user import User

HEARTBEAT_TTL = 45
ACTIVITY_TTL = 7
REFRESH_SECONDS = 15


@dataclass
class PresenceConnection:
    user_id: str
    seen: float = field(default_factory=monotonic)
    conversation: str | None = None
    activity: str | None = None
    activity_at: float = 0


# One entry per socket (not per user), so closing one tab doesn't disconnect others.
connections: dict[str, PresenceConnection] = {}
revision = 0


def invalidate():
    global revision
    revision += 1


def utcnow():
    return datetime.now(timezone.utc)


def timestamp(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).isoformat() if value.tzinfo is None else value.isoformat()


def insert_for(db):
    return sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert


async def checkpoint(db, uid, elapsed=0):
    stmt = insert_for(db)(ChatPresence).values(user_id=uid, visible=True, last_seen_at=utcnow() - timedelta(seconds=elapsed))
    await db.execute(stmt.on_conflict_do_update(
        index_elements=[ChatPresence.user_id],
        set_={"last_seen_at": stmt.excluded.last_seen_at},
        where=ChatPresence.visible.is_(True) & (
            ChatPresence.last_seen_at.is_(None) | (ChatPresence.last_seen_at < stmt.excluded.last_seen_at)
        ),
    ))


async def set_visibility(db, uid, visible):
    # Never restore a previously hidden last-seen time.
    stmt = insert_for(db)(ChatPresence).values(user_id=uid, visible=visible, last_seen_at=None)
    await db.execute(stmt.on_conflict_do_update(
        index_elements=[ChatPresence.user_id],
        set_={"visible": visible, "last_seen_at": None},
    ))
    await db.commit()
    if not visible:
        for connection in connections.values():
            if connection.user_id == uid:
                connection.activity = None
                connection.conversation = None
    invalidate()


async def peer_scope(db, uid):
    """Only participants of unlocked conversations; no arbitrary presence lookup."""
    mine = aliased(ConversationParticipant)
    peer = aliased(ConversationParticipant)
    rows = (await db.execute(
        select(
            Conversation.id,
            peer.user_id,
            ChatPresence.visible,
            ChatPresence.last_seen_at,
            User.role,
            User.display_name,
            User.verification_status,
            User.fanecto_verified,
        )
        .join(mine, mine.conversation_id == Conversation.id)
        .join(peer, peer.conversation_id == Conversation.id)
        .join(User, User.id == peer.user_id)
        .outerjoin(ChatPresence, ChatPresence.user_id == peer.user_id)
        .where(mine.user_id == uid, peer.user_id != uid, Conversation.restricted.is_(False),
               User.account_status == "active")
    )).all()
    return {
        (cid, pid): (
            visible is not False,
            last_seen,
            {
                "id": pid,
                "role": role,
                "display_name": display_name,
                "fanecto_verified": bool(fanecto_verified),
                "verification_status": verification_status or "unverified",
                "identity_verified": (verification_status or "unverified") == "verified",
            },
        )
        for cid, pid, visible, last_seen, role, display_name, verification_status, fanecto_verified in rows
    }


def snapshot(scope, own_visible=True, now=None):
    now = monotonic() if now is None else now
    peers = {}
    activities = {}
    if not own_visible:
        return {"peers": peers, "activities": activities}
    by_user = {}
    for connection in connections.values():
        if now - connection.seen <= HEARTBEAT_TTL:
            by_user.setdefault(connection.user_id, []).append(connection)
    for (cid, pid), entry in scope.items():
        visible, last_seen = entry[:2]
        identity = entry[2] if len(entry) > 2 and isinstance(entry[2], dict) else {}
        if not visible:
            continue
        current = by_user.get(pid, [])
        peers[pid] = {
            "online": bool(current),
            "last_seen": None if current else timestamp(last_seen),
            **identity,
        }
        values = [
            c.activity for c in current
            if c.conversation == cid and c.activity and now - c.activity_at <= ACTIVITY_TTL
        ]
        if values:
            activities.setdefault(cid, {})[pid] = "recording" if "recording" in values else "typing"
    return {"peers": peers, "activities": activities}
