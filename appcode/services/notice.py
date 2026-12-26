"""
The Admin's notice, such as a planned restart (#104). Server-side only.

One row in the database, so it survives a reload and a restart, and so
``manage.py notice`` can post one from the host. Everyone's page keeps
``/ws/notice`` open and is sent the notice, and each change to it.

A socket rather than a polled BFF call: only HTTP responses renew a login, so
polling would keep every open page signed in for good, and once the login did
expire it would ask for the password with nothing to do.

Other processes write the row, so the sockets look for changes instead of being
told. They share one read every ``REFRESH`` seconds however many are open.

A plain module: the cache must outlive a BFF call.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from services.auth import current_user_id
from services.db import get_db
from services.terminal_ws import CLOSE_FORBIDDEN, CLOSE_UNAUTHENTICATED, _same_origin

MAX_MESSAGE = 300
MAX_AHEAD = 366 * 86400
# How long a notice stays after its time, for a restart that runs late.
GRACE = 10 * 60
# "Now" is allowed: the page gives whole minutes, so this minute reads as past.
SLACK = 60
REFRESH = 2.0

router = APIRouter()

_lock = threading.Lock()
_cache: dict = {}


def current(now: Optional[float] = None) -> Optional[dict]:
    """The notice people should see: ``{"id", "message", "at"}``, or None."""
    now = time.time() if now is None else now
    with get_db() as conn:
        row = conn.execute("SELECT stamp, message, at FROM notice WHERE id = 1").fetchone()
    if row is None or (row["at"] and now > row["at"] + GRACE):
        return None
    return {"id": row["stamp"], "message": row["message"], "at": row["at"]}


def _unchanged(at: int) -> bool:
    """
    Whether ``at`` is the current notice's time, to the minute (all the page
    gives): its text can still be changed once a restart is running late.
    """
    up = current()
    return bool(up and up["at"] and up["at"] // 60 == at // 60)


def problem(message: str, at: int, now: Optional[float] = None) -> dict:
    """What is wrong with a notice, by field; empty when it can be posted."""
    now = time.time() if now is None else now
    if not message and not at:
        return {"message": "Write a message or give a time."}
    if len(message) > MAX_MESSAGE:
        return {"message": f"At most {MAX_MESSAGE} characters."}
    if at and at < now - SLACK and not _unchanged(at):
        return {"at": "That time has passed."}
    if at and at > now + MAX_AHEAD:
        return {"at": "That is more than a year away."}
    return {}


def post(message: str, at: int = 0) -> dict:
    """Replace the notice. ``at`` is the restart's Unix time, or 0. Raises ValueError."""
    message = " ".join(str(message or "").split())
    at = int(at or 0)
    wrong = problem(message, at)
    if wrong:
        raise ValueError(next(iter(wrong.values())))
    with get_db() as conn:
        # The stamp tells a page this is a new notice, so one that was hidden
        # shows again even when the text is the same.
        conn.execute(
            "INSERT OR REPLACE INTO notice (id, stamp, message, at) VALUES (1, ?, ?, ?)",
            (time.time_ns() // 1000, message, at),
        )
    _forget()
    return current()


def clear() -> bool:
    """Take the notice down. False when there was none."""
    with get_db() as conn:
        gone = conn.execute("DELETE FROM notice WHERE id = 1").rowcount > 0
    _forget()
    return gone


def clear_after_restart(now: Optional[float] = None) -> None:
    """
    At startup: drop a notice whose time has come, since this is the restart it
    announced. One for later stays, however soon: this may be a crash, and the
    planned restart is still to come. So does one with no time.
    """
    now = time.time() if now is None else now
    with get_db() as conn:
        conn.execute("DELETE FROM notice WHERE at > 0 AND at <= ?", (now,))
    _forget()


def _forget() -> None:
    with _lock:
        _cache.clear()


def _shared() -> tuple[Optional[dict], frozenset]:
    """
    The notice and the ids of every account, read at most every ``REFRESH``
    seconds for all sockets together.
    """
    with _lock:
        now = time.monotonic()
        if not _cache or now >= _cache["until"]:
            with get_db() as conn:
                accounts = frozenset(row["id"] for row in conn.execute("SELECT id FROM users"))
            _cache.update(until=now + REFRESH, notice=current(), accounts=accounts)
        return _cache["notice"], _cache["accounts"]


def _message(notice: Optional[dict]) -> str:
    # `left`: when the page should take it down by itself. A page whose login has
    # expired can't reconnect after the restart to be told.
    left = notice["at"] + GRACE - time.time() if notice and notice["at"] else None
    return json.dumps({"notice": notice, "left": left})


@router.websocket("/ws/notice")
async def notice_socket(websocket: WebSocket) -> None:
    if not _same_origin(websocket):
        await websocket.close(code=CLOSE_FORBIDDEN)
        return
    session = getattr(websocket, "session", None)
    user = session.get("user") if session else None
    user_id = current_user_id(user if isinstance(user, dict) else None)
    if not user_id or user_id not in (await asyncio.to_thread(_shared))[1]:
        await websocket.close(code=CLOSE_UNAUTHENTICATED)
        return
    await websocket.accept()

    # The page sends nothing; reading is how its leaving is noticed.
    gone = asyncio.ensure_future(websocket.receive_text())
    shown: object = ()   # not a notice and not None: the first pass always sends
    try:
        while not gone.done():
            notice, accounts = await asyncio.to_thread(_shared)
            if user_id not in accounts:   # deleted meanwhile
                await websocket.close(code=CLOSE_UNAUTHENTICATED)
                break
            if notice != shown:
                await websocket.send_text(_message(notice))
                shown = notice
            await asyncio.wait({gone}, timeout=REFRESH)
    except (WebSocketDisconnect, RuntimeError):
        pass   # closed while sending
    finally:
        if gone.done():
            gone.cancelled() or gone.exception()   # a disconnect is expected
        else:
            gone.cancel()
