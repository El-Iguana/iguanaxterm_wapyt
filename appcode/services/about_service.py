"""
BFF: whether a newer IguanaXterm release is out, for the About dialog and the
toolbar badge. The check and its cache are in ``release_check`` (a BFF module
is re-executed on every call, so it cannot keep them).
"""
from __future__ import annotations

import os

from pytincture.dataclass import backend_for_frontend, bff_policy

from services.auth import current_user_id
from services.db import current_role, get_db
from services.roles import ADMIN


@backend_for_frontend
@bff_policy(application="iguanaxterm")
class AboutService:
    def __init__(self, _user: dict = None) -> None:
        self._user = _user or {}
        self._user_id = current_user_id(self._user)

    def latest(self) -> dict:
        if not self._user_id:
            return {"ok": False, "error": "Not authenticated"}
        from services.release_check import latest_release

        result = {"ok": True, **latest_release()}
        install = os.environ.get("GANXTERM_INSTALL")
        if result.get("newer") and install == "windows":
            # The tray launcher updates (tools/updater.py). The page only
            # points there: a web request must never start an installer.
            result["update"] = {"tray": True}
        elif result.get("newer") and install == "linux":
            # Likewise: desktop/main.js catches the link and asks in its own dialog.
            result["update"] = {"app": True}
        elif result.get("newer") and install == "compose":
            with get_db() as conn:
                admin = current_role(conn, self._user_id) == ADMIN
            if admin:
                # Only told to Admins. The app never updates itself: that would
                # need the engine's socket, which is control of the host (#101).
                from services import live

                connections, people = live.summary()
                result["update"] = {"command": "scripts/update.sh",
                                    "connections": connections, "people": people}
        return result

    def rdp(self) -> dict:
        """Whether RDP desktops work here: "ready", "unreachable" or "off" (#55)."""
        if not self._user_id:
            return {"ok": False, "error": "Not authenticated"}
        from services.guacd import status

        return {"ok": True, "status": status()}
