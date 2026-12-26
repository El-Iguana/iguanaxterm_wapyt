"""
BFF: my own login for a site shared with me (#43).

Everything here is the caller's own: there is no way to ask about somebody
else's login, and no method returns a password or key.
"""
from __future__ import annotations

import paramiko
from pytincture.dataclass import backend_for_frontend, bff_policy

from services import logins
from services.access import LIST, site_access
from services.auth import current_user_id
from services.db import get_db
from services.paths import own_login_fields
from services.ssh import load_private_key


@backend_for_frontend
@bff_policy(application="iguanaxterm")
class LoginService:
    def __init__(self, _user: dict = None) -> None:
        self._user_id = current_user_id(_user or {})

    def _site(self, conn, session_id: int):
        """The site, if it is shared with the caller and asks for their login."""
        access = site_access(conn, int(session_id), self._user_id)
        if access is None or access["via"] != LIST:
            return None
        site = conn.execute("SELECT * FROM sessions WHERE id = ?", (int(session_id),)).fetchone()
        return site if site is not None and logins.asks(site) else None

    def state(self, session_id: int) -> dict:
        """Whether to ask before connecting, and what the dialog shows."""
        with get_db() as conn:
            site = self._site(conn, session_id)
            if site is None:
                return {"needed": False, "asks": False}
            return {**logins.state(conn, site, self._user_id), "asks": True,
                    "name": site["name"], "type": site["type"],
                    "host": site["host"], "port": site["port"]}

    def save(self, session_id: int, username: str = "", password: str = "",
             private_key: str = "", passphrase: str = "", remember: bool = False) -> dict:
        """
        Keep the caller's login for the next connection; ``remember`` keeps it
        for good. All secrets blank keeps the saved ones.
        """
        with get_db() as conn:
            site = self._site(conn, session_id)
            if site is None:
                return {"ok": False, "error": "Session not found"}
            fields = own_login_fields(site["type"])
            username = (username or "").strip() if "username" in fields else ""
            if not username and "username" in fields and site["type"] != "ftp":
                return {"ok": False, "errors": {"username": "Username is required"}}
            given = {"password": password or ""}
            if "private_key" in fields and (private_key or "").strip():
                try:
                    load_private_key(private_key.strip(), passphrase or "")
                except (paramiko.SSHException, ValueError) as exc:
                    return {"ok": False, "errors": {"private_key": str(exc)}}
                given.update(private_key=private_key.strip(), passphrase=passphrase or "")
            logins.save(conn, site, self._user_id, username, given, bool(remember))
        self._close_channels(session_id)
        return {"ok": True}

    def forget(self, session_id: int) -> dict:
        with get_db() as conn:
            logins.forget(conn, self._user_id, session_id)
        self._close_channels(session_id)
        return {"ok": True}

    def signing_out(self) -> dict:
        """Drop the logins that weren't to be remembered."""
        logins.forget_unremembered(self._user_id)
        return {"ok": True}

    def _close_channels(self, session_id: int) -> None:
        """File channels opened with the old login; the next use dials again."""
        from services.pool import sftp_pool, transfer_pool

        for pool in (sftp_pool, transfer_pool):
            pool.close_for(self._user_id, int(session_id))
