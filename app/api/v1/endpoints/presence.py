"""Authenticated WebSocket; credentials only in the first frame, never the URL."""
import asyncio
import json
from time import monotonic
from uuid import uuid4

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import get_settings
from app.core.security import decode_access_token
from app.database.session import get_db, get_session_factory
from app.models.messaging import ChatPresence
from app.models.user import User
from app.services import chat_presence as presence

router = APIRouter(prefix="/presence")


class Visibility(BaseModel):
    visible: StrictBool


@router.get("/settings", response_model=Visibility)
async def settings(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    row = await db.get(ChatPresence, user.id)
    return {"visible": row.visible if row else True}


@router.put("/settings", response_model=Visibility)
async def update_settings(body: Visibility, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    await presence.set_visibility(db, user.id, body.visible)
    return body


def parse_frame(raw):
    if len(raw) > 4096:
        raise ValueError("Oversized presence frame")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Invalid presence frame")
    return value


def access_subject(token):
    if not isinstance(token, str):
        raise ValueError("Invalid token")
    payload = decode_access_token(token)
    if payload.get("type") != "access" or not isinstance(payload.get("sub"), str):
        raise ValueError("Invalid token")
    return payload["sub"]


@router.websocket("/ws")
async def websocket_presence(ws: WebSocket):
    allowed = get_settings().effective_cors_origins
    origin = ws.headers.get("origin")
    if origin not in allowed and "*" not in allowed:
        await ws.close(code=1008)
        return
    await ws.accept()
    cid = uuid4().hex
    uid = None
    connection = None
    last_checkpoint = -float("inf")
    try:
        try:
            first = parse_frame(await asyncio.wait_for(ws.receive_text(), timeout=5))
            token = first.get("token")
            if first.get("type") != "auth":
                raise ValueError("Expected auth")
            uid = access_subject(token)
        except WebSocketDisconnect:
            return
        except Exception:
            await ws.close(code=4401)
            return
        factory = get_session_factory()
        scope = {}
        visible = False
        refreshed = -float("inf")
        version = -1
        last_sent = None
        last_emit = -float("inf")
        last_sent_at = -float("inf")
        last_input = 0.0
        while True:
            now = monotonic()
            if connection and now - connection.seen > presence.HEARTBEAT_TTL:
                await ws.close(code=1008)
                break
            if now - refreshed >= presence.REFRESH_SECONDS or version != presence.revision:
                current_version = presence.revision
                try:
                    access_subject(token)
                except Exception:
                    await ws.close(code=4401)
                    break
                async with factory() as db:
                    user = await db.get(User, uid)
                    if not user or user.account_status != "active" or decode_access_token(token).get("ver", 0) != user.auth_version:
                        await ws.close(code=4403)
                        break
                    preference = await db.get(ChatPresence, uid)
                    visible = preference is None or preference.visible
                    scope = await presence.peer_scope(db, uid)
                    if visible and now - last_checkpoint >= 30:
                        await presence.checkpoint(db, uid, elapsed=max(0, now - connection.seen) if connection else 0)
                        await db.commit()
                        last_checkpoint = now
                if connection is None:
                    if sum(c.user_id == uid for c in presence.connections.values()) >= 8:
                        await ws.close(code=1008)
                        break
                    connection = presence.PresenceConnection(uid)
                    presence.connections[cid] = connection
                if not visible:
                    connection.activity = None
                    connection.conversation = None
                refreshed, version = now, current_version
            if now - last_emit >= 1:
                data = presence.snapshot(scope, visible, now)
                if version != presence.revision:
                    continue
                if data != last_sent or now - last_sent_at >= 15:
                    await ws.send_json({"type": "presence", **data})
                    last_sent = data
                    last_sent_at = now
                last_emit = now
            try:
                frame = parse_frame(await asyncio.wait_for(ws.receive_text(), timeout=1))
            except asyncio.TimeoutError:
                continue
            except (ValueError, TypeError, KeyError):
                await ws.close(code=1008)
                break
            now = monotonic()
            if frame.get("type") == "heartbeat":
                connection.seen = now
                continue
            if now - last_input < 0.15 and frame.get("activity") is not None:
                continue
            last_input = now
            if frame.get("type") == "activity":
                activity, thread = frame.get("activity"), frame.get("conversation_id")
                if activity is None:
                    connection.activity = None
                    connection.conversation = None
                elif (visible and activity in ("typing", "recording") and isinstance(thread, str)
                      and any(conv_id == thread for conv_id, _ in scope)):
                    connection.activity = activity
                    connection.conversation = thread
                    connection.activity_at = now
    except WebSocketDisconnect:
        pass
    finally:
        if connection:
            presence.connections.pop(cid, None)
            if not any(c.user_id == uid for c in presence.connections.values()):
                # Persist the final observed time (including timeout cases).
                async with get_session_factory()() as db:
                    if visible:
                        await presence.checkpoint(db, uid, elapsed=max(0, monotonic() - connection.seen))
                        await db.commit()
