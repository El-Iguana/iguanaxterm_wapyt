"""
For the program that started this server on the same computer: the Windows
launcher and the Linux desktop app (#100, #102). Not for browsers.

It passes a random ``GANXTERM_LOCAL_TOKEN`` in the environment and sends it
back in a header, to ask what quitting would close. Without the variable, as
on every shared server, the route isn't there.
"""
from __future__ import annotations

import hmac
import os

from fastapi import APIRouter, HTTPException, Request

from services import live
from services.about import VERSION

HEADER = "X-IguanaXterm-Local"

router = APIRouter()


def token() -> str:
    return os.environ.get("GANXTERM_LOCAL_TOKEN", "").strip()


@router.get("/local/status")
async def status(request: Request) -> dict:
    given = request.headers.get(HEADER, "")
    if not token() or not hmac.compare_digest(given.encode(), token().encode()):
        raise HTTPException(status_code=404)
    connections, _people = live.summary()
    return {"version": VERSION, "connections": connections}
