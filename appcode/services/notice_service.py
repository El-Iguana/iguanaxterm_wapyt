"""
BFF: post or take down the notice everyone sees (#104). Admins only. The notice
itself, and the socket that delivers it, are in ``notice``.
"""
from __future__ import annotations

from pytincture.dataclass import backend_for_frontend, bff_policy

from services.auth import current_user_id
from services.db import current_role, get_db
from services.roles import ADMIN


@backend_for_frontend
@bff_policy(application="iguanaxterm", min_role="admin")
class NoticeService:
    def __init__(self, _user: dict = None) -> None:
        self._user = _user or {}
        self._user_id = current_user_id(self._user)

    def _refused(self) -> dict | None:
        """The role as the database has it now, not as it was at sign-in."""
        with get_db() as conn:
            if current_role(conn, self._user_id) != ADMIN:
                return {"ok": False, "error": "Only Admins can post a notice."}
        return None

    def get(self) -> dict:
        """The notice, and what a restart would close."""
        refused = self._refused()
        if refused:
            return refused
        from services import live, notice

        connections, people = live.summary()
        return {"ok": True, "notice": notice.current(),
                "connections": connections, "people": people}

    def post(self, message: str = "", at: int = 0) -> dict:
        refused = self._refused()
        if refused:
            return refused
        from services import notice

        message = " ".join(str(message or "").split())
        try:
            at = int(at or 0)
        except (TypeError, ValueError, OverflowError):
            return {"ok": False, "errors": {"at": "Not a time."}}
        wrong = notice.problem(message, at)
        if wrong:
            return {"ok": False, "errors": wrong}
        return {"ok": True, "notice": notice.post(message, at)}

    def clear(self) -> dict:
        refused = self._refused()
        if refused:
            return refused
        from services import notice

        notice.clear()
        return {"ok": True}
