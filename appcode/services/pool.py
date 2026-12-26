"""
The connection pools, and anything else that must outlive a single call.

**Not a BFF module, on purpose.** pytincture re-executes a BFF module's source
on every call (``backend/app.py``: ``prepare_call`` -> ``_load_source_module``),
so a module-level object in ``sftp_service.py`` was a new, empty pool on every
request. Every file-browser click dialled a fresh SSH connection and nothing
ever closed it: one Files open and five refreshes left 7 logins and ~14 live
sshd sessions on the test target. This module is imported normally and cached
in ``sys.modules``, so its objects are real singletons.

Rule for this app: **state that must persist lives here (or in another plain
module), never at module level in a file with ``@backend_for_frontend``.**
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

import paramiko

from services import ftp as ftp_helpers
from services import logins
from services import ssh as ssh_helpers
from services.access import no_longer, pin_host_key
from services.paths import LOGIN_REFUSED


# SFTP calls are blocking; they run here rather than on the event loop.
walk_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="sftp")

# How long a discarded connection stays open before it is closed; see discard().
_DISCARD_GRACE_SECONDS = 15

# Drop a pooled connection that has gone unused for this long.
_IDLE_TIMEOUT_SECONDS = 300


class _PooledConnection:
    __slots__ = ("client", "sftp", "lock", "last_used", "jobs")

    def __init__(self, client: paramiko.SSHClient, sftp: paramiko.SFTPClient) -> None:
        self.client = client
        self.sftp = sftp
        self.lock = threading.Lock()
        self.last_used = time.monotonic()
        # Folder downloads using it: they let go of the lock between files.
        self.jobs = 0


class SFTPPool:
    """
    One live SFTP channel per saved session, reused across calls.

    Keyed by ``(user_id, session_id)``. With site lists (#37) several people
    can open one site, and each gets their own channel: two people never share
    a connection, so one person's revoked access closes only theirs.
    """

    def __init__(self) -> None:
        self._connections: dict[tuple[int, int], _PooledConnection] = {}
        # How many open panes still want each connection. A session can be open
        # in several panes at once, and the first one closed must not pull the
        # channel out from under the others.
        self._refs: dict[tuple[int, int], int] = {}
        # Replaced by a newer login, but still finishing a transfer. Taking
        # access away must find these too.
        self._retired: list[tuple[tuple[int, int], _PooledConnection]] = []
        self._guard = threading.Lock()
        # One lock per session, held across the connect itself. Without it two
        # concurrent acquires for the same session both miss the cache and both
        # dial out; one connection is then overwritten in the dict and leaks,
        # and the extra dial adds to exactly the connection pressure that makes
        # a server reset the banner.
        self._dialing: dict[tuple[int, int], threading.Lock] = {}

    def _dial_lock(self, key: tuple[int, int]) -> threading.Lock:
        with self._guard:
            return self._dialing.setdefault(key, threading.Lock())

    def _evict_idle(self) -> None:
        cutoff = time.monotonic() - _IDLE_TIMEOUT_SECONDS
        # A held lock means a transfer is running on the channel right now.
        # last_used is stamped when a transfer starts, so a large one looks
        # idle after five minutes, and evicting it would cut it off mid-file.
        stale = [
            key
            for key, conn in self._connections.items()
            if conn.last_used < cutoff and not conn.lock.locked()
        ]
        for key in stale:
            conn = self._connections.pop(key, None)
            self._dialing.pop(key, None)
            # A browser that was closed or crashed never released its hold, so
            # idle eviction is what stops a stale refcount pinning a channel
            # open for the life of the process.
            self._refs.pop(key, None)
            if conn is not None:
                try:
                    conn.client.close()
                except Exception:
                    pass

    def _live(self, key: tuple[int, int]) -> Optional[_PooledConnection]:
        """A pooled connection that is still up, or None after discarding it."""
        with self._guard:
            self._evict_idle()
            conn = self._connections.get(key)
            if conn is None:
                return None
            transport = conn.client.get_transport()
            # is_active() is a local flag check. The original issued a full
            # listdir(".") round trip before *every* operation.
            if transport is not None and transport.is_active():
                conn.last_used = time.monotonic()
                return conn
            self._connections.pop(key, None)
        try:
            conn.client.close()
        except Exception:
            pass
        return None

    def acquire(self, user_id: int, session_id: int, session: dict) -> _PooledConnection:
        key = (user_id, session_id)
        conn = self._live(key)
        if conn is not None:
            return conn

        # Serialise dialling per session. The check is repeated inside the lock
        # because another caller may have connected while this one waited.
        with self._dial_lock(key):
            conn = self._live(key)
            if conn is not None:
                return conn

            client = _dial(session, session_id, user_id)
            conn = _PooledConnection(client, client.open_sftp())
            with self._guard:
                self._connections[key] = conn
            try:
                reason = no_longer(session, user_id, files=True)
                if reason:   # taken away, or changed, while it was dialling
                    raise PermissionError(reason)
            except BaseException:   # unchecked is as bad as refused
                # Only this one: a transfer on a retired one may go on, and if
                # access was taken away, whoever did that closes it.
                with self._guard:
                    if self._connections.get(key) is conn:
                        del self._connections[key]
                client.close()
                raise
            return conn

    def retain(self, user_id: int, session_id: int) -> int:
        """Register interest in a session's channel. Balanced by release()."""
        key = (int(user_id), int(session_id))
        with self._guard:
            self._refs[key] = self._refs.get(key, 0) + 1
            return self._refs[key]

    def release(self, user_id: int, session_id: int) -> int:
        """
        Drop one hold, closing the channel only when the last one goes.

        This is what ``disconnect`` means now. Closing outright was correct
        while one session could only be open once; with a pane per connection,
        the same session can be open several times over and the first pane
        closed would have killed the rest.
        """
        key = (int(user_id), int(session_id))
        with self._guard:
            remaining = self._refs.get(key, 0) - 1
            if remaining > 0:
                self._refs[key] = remaining
                return remaining
            self._refs.pop(key, None)
            conn = self._connections.pop(key, None)
            self._dialing.pop(key, None)
        if conn is not None:
            try:
                conn.client.close()
            except Exception:
                pass
        return 0

    def discard(self, user_id: int, session_id: int, conn: "_PooledConnection") -> None:
        """
        Drop one connection that can no longer be trusted, if it is still the
        pooled one. Holds are left alone: the next acquire dials a fresh
        channel for the same session.
        """
        key = (int(user_id), int(session_id))
        with self._guard:
            if self._connections.get(key) is not conn:
                return
            self._connections.pop(key, None)

        # Not closed at once: paramiko's read-ahead thread is usually still
        # sending its requests, and closing under it only makes that thread
        # die with an EOFError traceback in the log. It sends them all
        # straight away, so a short wait lets it finish first. Nothing else
        # can reach this connection now it has left the pool.
        def _close() -> None:
            try:
                conn.client.close()
            except Exception:
                pass

        timer = threading.Timer(_DISCARD_GRACE_SECONDS, _close)
        timer.daemon = True
        timer.start()

    def retire(self, user_id: int, session_id: int) -> None:
        """
        Dial afresh from now on, but let a transfer that is running finish.
        Holds are left alone, as in :meth:`discard`.
        """
        key = (int(user_id), int(session_id))
        with self._guard:
            conn = self._connections.pop(key, None)
            if conn is None:
                return
            self._retired.append((key, conn))
        self._close_when_idle(key, conn)

    def _close_when_idle(self, key: tuple[int, int], conn: "_PooledConnection") -> None:
        # Not right after it was last used either: a caller may have the
        # connection but not its lock yet.
        def _check() -> None:
            with self._guard:
                if (key, conn) not in self._retired:
                    return   # closed meanwhile
                busy = (conn.lock.locked() or conn.jobs
                        or time.monotonic() - conn.last_used < _DISCARD_GRACE_SECONDS)
                if not busy:
                    self._retired.remove((key, conn))
            if busy:
                self._close_when_idle(key, conn)
                return
            try:
                conn.client.close()
            except Exception:
                pass

        timer = threading.Timer(_DISCARD_GRACE_SECONDS, _check)
        timer.daemon = True
        timer.start()

    def close(self, session_id: int) -> None:
        """
        Force every channel to a site shut, whoever holds it.

        Deleting a session or a user must not leave a live channel to it, so
        this ignores refcounts rather than waiting them out. A shared site can
        be open for several people at once, and this closes all of them.
        """
        with self._guard:
            keys = [key for key in self._connections if key[1] == int(session_id)]
            keys += [key for key in self._refs if key[1] == int(session_id) and key not in keys]
            keys += [key for key, _conn in self._retired
                     if key[1] == int(session_id) and key not in keys]
        for user_id, sid in keys:
            self.close_for(user_id, sid)

    def close_for(self, user_id: int, session_id: int) -> None:
        """Force one person's channel to one site shut (their access was taken away)."""
        key = (int(user_id), int(session_id))
        with self._guard:
            self._refs.pop(key, None)
            self._dialing.pop(key, None)
            closing = [conn for owner, conn in self._retired if owner == key]
            self._retired = [entry for entry in self._retired if entry[0] != key]
            if key in self._connections:
                closing.append(self._connections.pop(key))
        for conn in closing:
            try:
                conn.client.close()
            except Exception:
                pass

    def keys(self) -> list:
        """The ``(user_id, session_id)`` pairs with a pooled channel, for live.recheck."""
        with self._guard:
            return [*self._connections, *(key for key, _conn in self._retired)]

    def close_all(self) -> None:
        with self._guard:
            connections = [*self._connections.values(), *(conn for _key, conn in self._retired)]
            self._retired.clear()
            self._connections.clear()
            self._refs.clear()
        for conn in connections:
            try:
                conn.client.close()
            except Exception:
                pass


sftp_pool = SFTPPool()


def _dial(session: dict, session_id: int, user_id: int):
    """
    A connected client for the file browser, whatever the protocol. A refused
    login of this person's own (#43) says so, in words the page knows.
    """
    logins.trying(session)
    try:
        client = _dial_protocol(session, session_id, user_id)
        logins.worked(session)
        return client
    except Exception as exc:
        if logins.was_refused(session, exc):
            raise PermissionError(LOGIN_REFUSED) from exc
        raise


def _dial_protocol(session: dict, session_id: int, user_id: int):
    """
    An FTP connection answers the same calls as paramiko's (see ``ftp.py``),
    so nothing past this point needs to know which one it got.
    """
    if session.get("type") == "ftp":
        return ftp_helpers.connect(
            session, on_learn_host_key=pin_host_key(session_id),
            on_refused=lambda exc: logins.was_refused(session, exc))
    if session.get("type") == "rdp":
        # The site's shared drive, in this person's folder (#76).
        from services import drive

        return drive.connect(session, user_id)
    if session.get("type") in ("telnet", "vnc"):
        raise PermissionError("This connection has no file browser")
    return ssh_helpers.connect(session, on_learn_host_key=pin_host_key(session_id))


# Transfers run on their own pool: a queued folder download holds one channel
# for as long as it takes, and sharing the interactive pool would freeze the
# file browser behind it. See transfer.py.
transfer_pool = SFTPPool()
