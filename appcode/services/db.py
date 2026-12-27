"""
SQLite storage and Fernet credential encryption. Server-side only.

Saved connection profiles hold SSH passwords and private keys, so they are
encrypted at rest with a key that lives outside the database. Losing
``secret.key`` means losing every stored credential — back it up, or pin it
with ``GANXTERM_SECRET_KEY``.
"""
from __future__ import annotations

import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

import bcrypt
from cryptography.fernet import Fernet

DATA_DIR = Path(os.environ.get("GANXTERM_DATA_DIR", Path(__file__).resolve().parents[2]))
DB_PATH = DATA_DIR / "iguanaxterm.db"
KEY_PATH = DATA_DIR / "secret.key"
SESSION_KEY_PATH = DATA_DIR / "session.key"
# Windows opens os.open() files in text mode unless told otherwise; the keys
# are bytes. (The 0o600 mode is ignored there: %LOCALAPPDATA% is per-user.)
_O_BINARY = getattr(os, "O_BINARY", 0)

# Marks a value as encrypted so a database carried over from the original app,
# where credentials were plaintext, keeps working until init_db() rewrites it.
_CRED_PREFIX = "fernet:"

# bcrypt cost. 12 is ~250ms per verify, which is the point, but it also means
# login is the most expensive endpoint in the app — see the rate limiting in
# auth.py.
_BCRYPT_ROUNDS = 12

_fernet: Optional[Fernet] = None
_fernet_lock = threading.Lock()


def _load_fernet() -> Fernet:
    """
    Resolve the encryption key once per process.

    The original reloaded the key file on every encrypt and decrypt; this
    caches it behind a lock so concurrent SFTP threads cannot race on first use.
    """
    global _fernet
    if _fernet is not None:
        return _fernet
    with _fernet_lock:
        if _fernet is not None:
            return _fernet
        env_key = os.environ.get("GANXTERM_SECRET_KEY", "").strip()
        if env_key:
            _fernet = Fernet(env_key.encode())
            return _fernet
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if KEY_PATH.exists():
            _fernet = Fernet(KEY_PATH.read_bytes().strip())
            return _fernet
        key = Fernet.generate_key()
        # Write with the restrictive mode already in place: creating the file
        # world-readable and chmod-ing afterwards leaves a window where the key
        # is exposed.
        fd = os.open(KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o600)
        try:
            os.write(fd, key)
        finally:
            os.close(fd)
        _fernet = Fernet(key)
        return _fernet


def session_secret() -> str:
    """
    The cookie-signing secret for pytincture's session middleware.

    Persisted rather than generated per boot: a fresh secret invalidates every
    signed cookie, so everyone would be logged out on each restart.
    ``GANXTERM_SESSION_SECRET`` overrides it, which is what a multi-replica
    deployment needs so replicas accept each other's cookies.
    """
    from_env = os.environ.get("GANXTERM_SESSION_SECRET", "").strip()
    if from_env:
        return from_env
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if SESSION_KEY_PATH.exists():
        existing = SESSION_KEY_PATH.read_text(encoding="ascii").strip()
        if existing:
            return existing
    secret = secrets.token_urlsafe(48)
    fd = os.open(SESSION_KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_BINARY, 0o600)
    try:
        os.write(fd, secret.encode())
    finally:
        os.close(fd)
    return secret


def encrypt(value: str) -> str:
    if not value:
        return ""
    return _CRED_PREFIX + _load_fernet().encrypt(value.encode()).decode()


def decrypt(value: str) -> str:
    if not value:
        return ""
    if not value.startswith(_CRED_PREFIX):
        return value  # legacy plaintext, rewritten on next save
    return _load_fernet().decrypt(value[len(_CRED_PREFIX):].encode()).decode()


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(_BCRYPT_ROUNDS)).decode()


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except (ValueError, TypeError):
        return False


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL lets the SFTP worker threads read while a write is in flight; the
    # original blocked readers on every write.
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    username   TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash    TEXT    NOT NULL,
    -- 'admin', 'power' or 'user' (services/roles.py). is_admin is kept equal
    -- to role = 'admin' for one release, for anything still reading it.
    role       TEXT    NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'power', 'user')),
    is_admin   INTEGER NOT NULL DEFAULT 0,
    -- Who created the account. NULL for the first admin, for accounts made
    -- at the console, and for accounts that predate the column.
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    -- 1 while the password is one this person did not choose: the install
    -- default, or one an administrator set. The app asks them to change it
    -- on every load until they do.
    must_change_pw INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name        TEXT    NOT NULL,
    folder      TEXT    NOT NULL DEFAULT '',
    type        TEXT    NOT NULL DEFAULT 'ssh',
    host        TEXT    NOT NULL,
    port        INTEGER NOT NULL DEFAULT 22,
    username    TEXT    NOT NULL DEFAULT '',
    password    TEXT    NOT NULL DEFAULT '',
    private_key TEXT    NOT NULL DEFAULT '',
    passphrase  TEXT    NOT NULL DEFAULT '',  -- the private key's, encrypted like it
    description TEXT    NOT NULL DEFAULT '',
    host_key    TEXT    NOT NULL DEFAULT '',
    via_session_id INTEGER NOT NULL DEFAULT 0,
    -- Per-protocol settings as JSON (RDP's domain, security, ..., #56), so a
    -- new protocol doesn't add columns. Never holds a secret.
    options     TEXT    NOT NULL DEFAULT '{}',
    -- An RDP site's Remote Desktop Gateway (#75): its password, encrypted
    -- like the site's, and its certificate pin (rdp-sha256:), as host_key.
    gateway_password TEXT NOT NULL DEFAULT '',
    gateway_key TEXT    NOT NULL DEFAULT '',
    -- 1: people the site is shared with use their own login (#43).
    own_login   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

-- Site lists (#37): a named set of saved sites that its owner assigns to
-- people. Items reference sites rather than copying them, so changing a
-- site's password changes it for everyone at once. Who may reach a site
-- through a list is decided in services/access.py, nowhere else.
CREATE TABLE IF NOT EXISTS site_lists (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name        TEXT    NOT NULL,
    description TEXT    NOT NULL DEFAULT '',
    allow_files INTEGER NOT NULL DEFAULT 0,  -- members also get the file browser
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS site_list_items (
    list_id    INTEGER NOT NULL REFERENCES site_lists(id) ON DELETE CASCADE,
    session_id INTEGER NOT NULL REFERENCES sessions(id)   ON DELETE CASCADE,
    PRIMARY KEY (list_id, session_id)
);
CREATE INDEX IF NOT EXISTS idx_site_list_items_session ON site_list_items(session_id);

CREATE TABLE IF NOT EXISTS site_list_members (
    list_id INTEGER NOT NULL REFERENCES site_lists(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id)      ON DELETE CASCADE,
    PRIMARY KEY (list_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_site_list_members_user ON site_list_members(user_id);

-- A person's own, remembered login for a site shared with them (#43), its
-- secrets encrypted like the site's. services/logins.py has the rules.
CREATE TABLE IF NOT EXISTS site_logins (
    user_id     INTEGER NOT NULL REFERENCES users(id)    ON DELETE CASCADE,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    username    TEXT    NOT NULL DEFAULT '',
    password    TEXT    NOT NULL DEFAULT '',
    private_key TEXT    NOT NULL DEFAULT '',
    passphrase  TEXT    NOT NULL DEFAULT '',
    target      TEXT    NOT NULL,              -- the machine it was given for
    stamp       TEXT    NOT NULL,              -- changes with every save
    refused     INTEGER NOT NULL DEFAULT 0,    -- 1: ask before using it again
    PRIMARY KEY (user_id, session_id)
);

-- One workspace layout per user: which connections were open, where they sat
-- in the grid, and which mode was in use. Opaque JSON rather than columns,
-- because the shape belongs to the UI and will change with it.
CREATE TABLE IF NOT EXISTS layouts (
    user_id    INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    payload    TEXT    NOT NULL DEFAULT '',
    updated_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- The one notice everyone sees (#104), or no row. `at` is a Unix time, 0 for
-- none; `stamp` changes with every post (services/notice.py).
CREATE TABLE IF NOT EXISTS notice (
    id      INTEGER PRIMARY KEY CHECK (id = 1),
    stamp   INTEGER NOT NULL,
    message TEXT    NOT NULL DEFAULT '',
    at      INTEGER NOT NULL DEFAULT 0
);
"""


# The first account's password when GANXTERM_ADMIN_PASS is not set. Easy on
# purpose: the account is flagged, and the app asks for a new password on
# every load until it is changed. "changeme" was the default before.
DEFAULT_ADMIN_PASSWORD = "change_me"
_KNOWN_DEFAULTS = (DEFAULT_ADMIN_PASSWORD, "changeme")


def init_db() -> None:
    """Create the schema, migrate an older database, and seed the first admin."""
    with get_db() as conn:
        conn.executescript(SCHEMA)

        # Columns added after the original 1.x schema.
        existing = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        for column, definition in (
            ("type", "TEXT NOT NULL DEFAULT 'ssh'"),
            ("folder", "TEXT NOT NULL DEFAULT ''"),
            ("host_key", "TEXT NOT NULL DEFAULT ''"),
            # A VNC profile's SSH session to tunnel through; 0 means direct.
            ("via_session_id", "INTEGER NOT NULL DEFAULT 0"),
            # The private key's passphrase, encrypted (2.1.1). ssh.py always
            # asked for one; nothing stored it, so encrypted keys never worked.
            ("passphrase", "TEXT NOT NULL DEFAULT ''"),
            # Per-protocol settings, JSON (2.4.0, RDP).
            ("options", "TEXT NOT NULL DEFAULT '{}'"),
            # An RDP site's gateway password (encrypted) and certificate pin (#75).
            ("gateway_password", "TEXT NOT NULL DEFAULT ''"),
            ("gateway_key", "TEXT NOT NULL DEFAULT ''"),
            # Each person logs in themselves (2.8.0, #43).
            ("own_login", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in existing:
                conn.execute(f"ALTER TABLE sessions ADD COLUMN {column} {definition}")

        users = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "must_change_pw" not in users:
            conn.execute("ALTER TABLE users ADD COLUMN must_change_pw INTEGER NOT NULL DEFAULT 0")
            # Accounts created before the flag existed: flag any still on a
            # known default password.
            for row in conn.execute("SELECT id, pw_hash FROM users").fetchall():
                if any(verify_password(known, row["pw_hash"]) for known in _KNOWN_DEFAULTS):
                    conn.execute("UPDATE users SET must_change_pw = 1 WHERE id = ?", (row["id"],))

        if "role" not in users:
            # 2.3.0: roles replace is_admin. Admins stay Admin and every other
            # account becomes a Power User, so nobody loses their saved sites.
            conn.execute(
                "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user' "
                "CHECK (role IN ('admin', 'power', 'user'))"
            )
            conn.execute(
                "UPDATE users SET role = CASE WHEN is_admin = 1 THEN 'admin' ELSE 'power' END"
            )
        if "created_by" not in users:
            conn.execute(
                "ALTER TABLE users ADD COLUMN created_by INTEGER "
                "REFERENCES users(id) ON DELETE SET NULL"
            )

        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            admin_user = os.environ.get("GANXTERM_ADMIN_USER", "admin")
            from_env = os.environ.get("GANXTERM_ADMIN_PASS", "")
            admin_pass = from_env or DEFAULT_ADMIN_PASSWORD
            # Flagged either way: nobody chose this password in the app.
            conn.execute(
                "INSERT INTO users (username, pw_hash, role, is_admin, must_change_pw) "
                "VALUES (?, ?, 'admin', 1, 1)",
                (admin_user, hash_password(admin_pass)),
            )
            source = (
                "the password from GANXTERM_ADMIN_PASS" if from_env
                else f"the default password {DEFAULT_ADMIN_PASSWORD!r}"
            )
            banner = "=" * 58
            # A password from the environment is deliberately not echoed: the
            # original printed it, which puts it in the container log.
            print(
                f"\n{banner}\n"
                f"  Created the initial admin account: {admin_user!r}\n"
                f"  with {source}.\n"
                f"  IguanaXterm asks for a new one on every load until it is changed.\n"
                f"{banner}\n",
                flush=True,
            )

        _migrate_plaintext_credentials(conn)


def _migrate_plaintext_credentials(conn: sqlite3.Connection) -> None:
    """
    Encrypt any credential still stored as plaintext.

    Unlike the original, this only touches rows that actually need it, so a
    database that has already been migrated costs one indexed scan rather than
    a decrypt/re-encrypt of every row on every boot.
    """
    rows = conn.execute(
        "SELECT id, password, private_key FROM sessions "
        "WHERE (password <> '' AND password NOT LIKE 'fernet:%') "
        "   OR (private_key <> '' AND private_key NOT LIKE 'fernet:%')"
    ).fetchall()
    for row in rows:
        conn.execute(
            "UPDATE sessions SET password = ?, private_key = ? WHERE id = ?",
            (
                encrypt(row["password"]) if row["password"] else "",
                encrypt(row["private_key"]) if row["private_key"] else "",
                row["id"],
            ),
        )
    if rows:
        print(f"  Encrypted credentials for {len(rows)} saved session(s).", flush=True)


def set_role(conn: sqlite3.Connection, user_id: int, role: str) -> bool:
    """
    Change an account's role, keeping ``is_admin`` in step. False when no such
    account. Callers do the permission and last-admin checks.
    """
    from services.roles import ADMIN, is_role

    if not is_role(role):
        raise ValueError(f"unknown role {role!r}")
    cursor = conn.execute(
        "UPDATE users SET role = ?, is_admin = ? WHERE id = ?",
        (role, int(role == ADMIN), int(user_id)),
    )
    return cursor.rowcount > 0


def current_role(conn: sqlite3.Connection, user_id: int) -> str:
    """
    The account's role as the database has it now, or "" if it is gone.

    Write paths check this rather than the session's claims, so a demotion
    takes effect on the next call instead of at the next sign-in.
    """
    row = conn.execute("SELECT role FROM users WHERE id = ?", (int(user_id),)).fetchone()
    return row["role"] if row else ""


def admin_count(conn: sqlite3.Connection, excluding: int = 0) -> int:
    """How many Admins there are, not counting ``excluding``."""
    return conn.execute(
        "SELECT COUNT(*) FROM users WHERE role = 'admin' AND id <> ?", (int(excluding),)
    ).fetchone()[0]
