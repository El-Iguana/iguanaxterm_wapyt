"""
A person's own login for a shared site (#43). Server-side only.

A site whose owner ticked **Each person logs in themselves** is opened by the
people it's shared with using their own username and password or key, never the
owner's. ``access.resolve_site`` asks :func:`current` for it.

- **Remembered** logins are in the ``site_logins`` table, one per person and
  site; the others are kept in this process until sign-out, a restart, or
  ``_KEEP_SECONDS`` without use. Both hold the secrets encrypted, and only
  ``access.py`` decrypts them. No service returns one to anybody, its own
  person included.
- **A login belongs to the machine it was given for** (:func:`_target`). When
  the owner points the site somewhere else, the login isn't sent there: the
  person is asked again. Otherwise an owner could collect passwords by
  changing the host.
- **A refused login is kept but not used**, so a wrong password isn't tried
  over and over against a lockout, and the person can try a saved key again
  without pasting it.

A plain module: the unremembered logins must outlive a BFF call.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from typing import Optional

import paramiko

from services.db import encrypt, get_db
from services.paths import own_login_fields

SECRETS = ("password", "private_key", "passphrase")

# An unremembered login goes after this long without a new connection.
_KEEP_SECONDS = 12 * 3600

_REACHABLE = (
    "SELECT 1 FROM site_list_items i "
    "JOIN site_list_members m ON m.list_id = i.list_id "
    "JOIN sessions s ON s.id = i.session_id "
    "WHERE i.session_id = {site} AND m.user_id = {user} AND s.own_login = 1"
)

_lock = threading.Lock()
_unremembered: dict[tuple[int, int], dict] = {}
_hangups: dict[str, float] = {}   # login stamp -> when a server last hung up on it
_HANGUP_SECONDS = 600


def _target(conn: sqlite3.Connection, site) -> str:
    """Every machine this site's login is sent to, or sent through."""
    try:
        options = json.loads(site["options"] or "{}")
    except (TypeError, ValueError):
        options = {}
    via = None
    if site["via_session_id"]:
        via = conn.execute(
            "SELECT host, port FROM sessions WHERE id = ?", (site["via_session_id"],)
        ).fetchone()
    gateway = [options.get("gateway_host"), options.get("gateway_port"),
               options.get("gateway_same_login", True)] if options.get("gateway_host") else None
    return json.dumps([site["type"], site["host"], int(site["port"] or 0),
                       list(via) if via else None, gateway])


def _stored(conn: sqlite3.Connection, site, user_id: int) -> Optional[dict]:
    """This person's login for the site as it is now, refused or not."""
    key = (int(user_id), int(site["id"]))
    with _lock:
        login = _unremembered.get(key)
        if login and time.monotonic() - login["used"] > _KEEP_SECONDS:
            del _unremembered[key]
            login = None
    if login is None:
        row = conn.execute(
            "SELECT * FROM site_logins WHERE user_id = ? AND session_id = ?", key
        ).fetchone()
        login = {**dict(row), "remembered": True} if row else None
    return login if login and login["target"] == _target(conn, site) else None


def current(conn: sqlite3.Connection, site, user_id: int) -> Optional[dict]:
    """The login to connect with, secrets still encrypted, or None to ask for one."""
    login = _stored(conn, site, user_id)
    if login is None or login["refused"]:
        return None
    if not login["remembered"]:
        login["used"] = time.monotonic()
    return login


def state(conn: sqlite3.Connection, site, user_id: int) -> dict:
    """What the page may know about it: no secrets."""
    login = _stored(conn, site, user_id)
    return {
        "needed": login is None or bool(login["refused"]),
        "refused": bool(login and login["refused"]),
        "saved": login is not None,
        "remembered": bool(login and login["remembered"]),
        "username": login["username"] if login else "",
    }


def save(conn: sqlite3.Connection, site, user_id: int, username: str, given: dict,
         remember: bool) -> None:
    """
    Keep a login. ``given`` has the plain secrets; when all are blank, the
    saved ones are kept and tried again.
    """
    key = (int(user_id), int(site["id"]))
    old = _stored(conn, site, user_id)
    if old and not any(given.get(name) for name in SECRETS):
        hidden = {name: old[name] for name in SECRETS}
    else:
        hidden = {name: encrypt(given.get(name) or "") for name in SECRETS}
    login = {"username": username, **hidden, "target": _target(conn, site),
             "stamp": secrets.token_hex(8), "refused": 0}
    conn.execute("DELETE FROM site_logins WHERE user_id = ? AND session_id = ?", key)
    with _lock:
        _unremembered.pop(key, None)
        if not remember:
            _unremembered[key] = {**login, "remembered": False, "used": time.monotonic()}
    if remember:
        conn.execute(
            "INSERT INTO site_logins (user_id, session_id, username, password, private_key, "
            "passphrase, target, stamp, refused) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*key, *login.values()),
        )


def forget(conn: sqlite3.Connection, user_id: int, session_id: int) -> None:
    key = (int(user_id), int(session_id))
    conn.execute("DELETE FROM site_logins WHERE user_id = ? AND session_id = ?", key)
    with _lock:
        _unremembered.pop(key, None)


def forget_unremembered(user_id: int) -> None:
    """Signing out."""
    with _lock:
        for key in [key for key in _unremembered if key[0] == int(user_id)]:
            del _unremembered[key]


def prune(conn: sqlite3.Connection) -> None:
    """Drop logins for sites the person lost, or that stopped asking for one."""
    conn.execute("DELETE FROM site_logins WHERE NOT EXISTS ("
                 + _REACHABLE.format(site="site_logins.session_id", user="site_logins.user_id")
                 + ")")
    with _lock:
        for user_id, session_id in list(_unremembered):
            if not conn.execute(_REACHABLE.format(site="?", user="?"),
                                (session_id, user_id)).fetchone():
                del _unremembered[(user_id, session_id)]


def was_refused(profile: dict, exc: BaseException) -> bool:
    """
    Whether ``exc`` means the site turned down this person's own login. If so
    it isn't used again until they confirm or change it.

    A desktop's SSH tunnel uses its owner's login, so an SSH refusal counts
    only for an SSH site.
    """
    from services.ftp import FTPLoginRefused
    from services.guacd import GuacdError
    from services.rfb import LoginRefused

    if not profile.get("login_stamp"):
        return False
    kind = profile.get("type")
    if kind in ("ssh", "sftp"):
        # Paramiko also raises it when the server stalls or hangs up meanwhile.
        refused = isinstance(exc, paramiko.AuthenticationException) and "timeout" not in str(exc)
        if refused and "transport shut down" in str(exc):
            refused = _hung_up_before(profile)
    elif kind == "ftp":
        refused = isinstance(exc, FTPLoginRefused)
    elif kind == "vnc":
        refused = isinstance(exc, LoginRefused)
    else:
        # guacd uses the same code for "Security negotiation failed".
        refused = (isinstance(exc, GuacdError) and exc.code == "769"
                   and "negotiation" not in exc.message and not _own_gateway(profile))
    if refused:
        _mark_refused(profile["login_user"], profile["id"], profile["login_stamp"])
    return refused


def _hung_up_before(profile: dict) -> bool:
    """
    A server that hangs up while signing in: once can be the network, twice
    with the same login is one that does so on a wrong password. Attempts that
    were under way together (two panes, say) are one hang-up.
    """
    now, stamp = time.monotonic(), profile["login_stamp"]
    with _lock:
        for old in [old for old, when in _hangups.items() if now - when > _HANGUP_SECONDS]:
            del _hangups[old]
        return profile.get("login_tried", now) > _hangups.setdefault(stamp, now)


def trying(profile: dict) -> None:
    """Signing in starts now, after any wait for another connection to it."""
    profile["login_tried"] = time.monotonic()


def worked(profile: dict) -> None:
    """This login just signed in: an earlier hang-up was the network."""
    with _lock:
        _hangups.pop(profile.get("login_stamp") or "", None)


def _own_gateway(profile: dict) -> bool:
    """A gateway with a login of its own: a refusal may be about that one."""
    try:
        options = json.loads(profile.get("options") or "{}")
    except (TypeError, ValueError):
        return False
    return bool(options.get("gateway_host")) and not options.get("gateway_same_login", True)


def _mark_refused(user_id: int, session_id: int, stamp: str) -> None:
    # By stamp: a login saved while this one was being tried isn't touched.
    with _lock:
        login = _unremembered.get((int(user_id), int(session_id)))
        if login and login["stamp"] == stamp:
            login["refused"] = 1
            return
    with get_db() as conn:
        conn.execute(
            "UPDATE site_logins SET refused = 1 "
            "WHERE user_id = ? AND session_id = ? AND stamp = ?",
            (int(user_id), int(session_id), stamp),
        )


def asks(site) -> bool:
    """Whether people the site is shared with log in themselves."""
    return bool(site["own_login"]) and bool(own_login_fields(site["type"]))
