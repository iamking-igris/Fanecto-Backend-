"""Authenticated live-update WebSocket and navbar badge summary."""
from __future__ import annotations

import asyncio
import json
from contextlib import suppress

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import get_settings
from app.core.security import decode_access_token
from app.database.session import get_db, get_session_factory
from app.models.user import User
from app.services.badges import badge_summary
from app.services.realtime import HEARTBEAT_SECONDS, manager

router = APIRouter(tags=["realtime"])


def _access_subject(token: str | None) -> str:
    if not token or not isinstance(token, str):
        raise ValueError("Invalid token")
    payload = decode_access_token(token)
    if payload.get("type") != "access" or not isinstance(payload.get("sub"), str):
        raise ValueError("Invalid token")
    return payload["sub"]


def _origin_allowed(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    allowed = get_settings().effective_cors_origins
    return origin in allowed or "*" in allowed


async def _authenticate(token: str | None) -> User | None:
    try:
        user_id = _access_subject(token)
    except Exception:
        return None
    factory = get_session_factory()
    async with factory() as db:
        user = await db.get(User, user_id)
        if not user or user.account_status != "active" or decode_access_token(token).get("ver", 0) != user.auth_version:
            return None
        db.expunge(user)
        return user


async def live_updates_socket(websocket: WebSocket, token: str | None) -> None:
    if not _origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    user = await _authenticate(token)
    if user is None:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    accepted = await manager.connect(user.id, websocket)
    if not accepted:
        await websocket.close(code=1008)
        return
    heartbeat = asyncio.create_task(_heartbeat(websocket, token))
    try:
        await websocket.send_json({"type": "connected", "payload": {"user_id": user.id}})
        while True:
            raw = await websocket.receive_text()
            if _is_ping(raw):
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    except Exception:
        with suppress(Exception):
            await websocket.close()
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat
        await manager.disconnect(user.id, websocket)


def _is_ping(raw: str) -> bool:
    text = (raw or "").strip()
    if text.lower() == "ping":
        return True
    if len(text) > 4096:
        return False
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return False
    return isinstance(value, dict) and str(value.get("type", "")).lower() == "ping"


async def _heartbeat(websocket: WebSocket, token: str | None) -> None:
    try:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            if await _authenticate(token) is None:
                await websocket.close(code=4401)
                return
            await websocket.send_json({"type": "heartbeat"})
    except Exception:
        return


@router.websocket("/ws")
async def websocket_live_updates(
    websocket: WebSocket,
    token: str | None = Query(default=None),
) -> None:
    await live_updates_socket(websocket, token)


@router.get("/badges")
async def badges(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, int]:
    return await badge_summary(db, user)
