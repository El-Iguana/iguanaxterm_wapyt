#!/usr/bin/env python3
"""
IguanaXterm administration from the command line.

    python manage.py health                  # exit 0 when the app answers
    python manage.py health --rdp            # ... and say whether guacd (RDP) answers
    python manage.py probe host.docker.internal 22       # can the app reach it?
    python manage.py users                   # list accounts
    python manage.py set-role alice power    # admin, power or user
    python manage.py reset-password admin    # prompts for the new password
    python manage.py reset-password alice --create   # …or makes an admin
    python manage.py import-data backup.tgz  # a server's data into an empty install
    python manage.py notice "Updating" --in 30   # everyone sees it; --clear removes it

In a container (compose):

    docker compose exec iguanaxterm python manage.py users
    docker compose exec -it iguanaxterm python manage.py reset-password admin

``--password-stdin`` reads the password from standard input instead of
prompting, for scripts. It works on an existing database only; it does not
start the web service.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "appcode"))


def _load_dotenv() -> None:
    """The same .env the service reads when run outside a container."""
    env_path = HERE / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def health(rdp: bool = False) -> int:
    """
    GET /healthz on this machine. The Host header is the canonical origin's,
    because behind a reverse proxy the app answers only to its public name.

    ``--rdp`` also says whether guacd answers. It never changes the exit code
    (guacd down disables RDP, nothing else), and the container healthcheck
    leaves it off so a slow guacd can't push it past its 5 s timeout.
    """
    import urllib.request

    port = os.getenv("PORT", "8765")
    origin = os.getenv("GANXTERM_CANONICAL_ORIGIN", f"http://127.0.0.1:{port}")
    host = urlsplit(origin).hostname or "127.0.0.1"
    request = urllib.request.Request(f"http://127.0.0.1:{port}/healthz", headers={"Host": host})
    try:
        with urllib.request.urlopen(request, timeout=4) as response:
            healthy = response.status == 200
    except Exception as exc:  # noqa: BLE001 - the exit code is the answer
        print(f"unhealthy: {exc}", file=sys.stderr)
        return 1
    if not rdp:
        return 0 if healthy else 1
    try:
        from services.guacd import status as guacd_status

        print({"ready": "RDP: ready (guacd answers)",
               "unreachable": "RDP: guacd is not reachable",
               "off": "RDP: not set up (GANXTERM_GUACD unset)"}[guacd_status()])
    except Exception:  # noqa: BLE001
        pass
    return 0 if healthy else 1


def probe(host: str, port: int) -> int:
    """
    Can this container open a TCP connection to ``host:port``? The first thing
    to check when a session times out: it tells a server that is not listening
    where the container looks apart from a wrong password or a firewall.
    """
    import socket

    try:
        addresses = sorted({info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})
    except OSError as exc:
        print(f"{host}: name does not resolve here ({exc})")
        return 1
    try:
        socket.create_connection((host, port), timeout=5).close()
    except OSError as exc:
        print(f"{host} ({', '.join(addresses)}) port {port}: NOT reachable — {exc}")
        if "refused" in str(exc).lower():
            print("  Something answers at that address but nothing listens on the port —\n"
                  "  often a server that listens on 127.0.0.1 only. See INSTALL.md,\n"
                  "  \"Servers on the same computer\".")
        return 1
    print(f"{host} ({', '.join(addresses)}) port {port}: reachable")
    return 0


def users() -> int:
    from services.db import get_db, init_db

    init_db()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT username, role, created_at FROM users ORDER BY username COLLATE NOCASE"
        ).fetchall()
    for row in rows:
        print(f"{row['username']:<24} {row['role']:<6} created {row['created_at']}")
    return 0


def set_role_command(username: str, role: str) -> int:
    """Change a role from the console, e.g. to get an Admin back."""
    from services.db import admin_count, get_db, init_db, set_role

    init_db()
    with get_db() as conn:
        row = conn.execute("SELECT id, role FROM users WHERE username = ?", (username,)).fetchone()
        if row is None:
            print(f"No user {username!r}.", file=sys.stderr)
            return 1
        if row["role"] == "admin" and role != "admin" and admin_count(conn, excluding=row["id"]) == 0:
            print(f"{username} is the last admin; make someone else admin first.", file=sys.stderr)
            return 1
        set_role(conn, row["id"], role)
    print(f"{username} is now {role}.")
    return 0


def reset_password(username: str, create: bool, from_stdin: bool) -> int:
    from services.db import get_db, hash_password, init_db

    if from_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass(f"New password for {username}: ")
        if getpass.getpass("Again: ") != password:
            print("The passwords do not match.", file=sys.stderr)
            return 1
    if len(password) < 8:
        print("A password needs at least 8 characters.", file=sys.stderr)
        return 1

    init_db()
    with get_db() as conn:
        cursor = conn.execute(
            # Whoever runs this chooses the password: no reminder to change it.
            "UPDATE users SET pw_hash = ?, must_change_pw = 0 WHERE username = ?",
            (hash_password(password), username),
        )
        if cursor.rowcount:
            print(f"Password changed for {username}.")
            return 0
        if not create:
            print(f"No user {username!r}; add --create to make an administrator.", file=sys.stderr)
            return 1
        conn.execute(
            "INSERT INTO users (username, pw_hash, role, is_admin) VALUES (?, ?, 'admin', 1)",
            (username, hash_password(password)),
        )
    print(f"Created administrator {username}.")
    return 0


def notice(message: str, minutes: int | None, remove: bool) -> int:
    """
    Show, post or clear the notice everyone sees. The time is given in minutes
    from now: a container's clock is usually UTC, so "18:00" typed here would
    not be the 18:00 people expect.
    """
    import time

    from services import notice as notices
    from services.db import init_db

    init_db()
    if remove:
        print("Notice cleared." if notices.clear() else "There is no notice.")
        return 0
    if message or minutes is not None:
        try:
            notices.post(message, int(time.time()) + minutes * 60 if minutes is not None else 0)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
    shown = notices.current()
    if shown is None:
        print("There is no notice.")
        return 0
    left = round((shown["at"] - time.time()) / 60)
    timing = "" if not shown["at"] else f"restart in {left} min" if left > 0 else "restart due"
    print("Notice: " + " - ".join(part for part in (timing, shown["message"]) if part))
    return 0


_IMPORT_FILES = ("iguanaxterm.db", "iguanaxterm.db-wal", "secret.key", "session.key")


def _collect(source: Path, into: Path) -> None:
    """Copy just the data files out of a folder or a .tar/.tgz backup."""
    import shutil
    import tarfile

    if source.is_dir():
        for name in _IMPORT_FILES:
            if (source / name).is_file():
                shutil.copyfile(source / name, into / name)
        return
    with tarfile.open(source) as archive:
        for member in archive:
            # By exact name at the top level, read as a stream: nothing in the
            # archive decides where anything is written.
            name = member.name.removeprefix("./")
            if name in _IMPORT_FILES and member.isfile():
                with open(into / name, "wb") as out:
                    shutil.copyfileobj(archive.extractfile(member), out)


def import_data(source: Path) -> int:
    """
    Bring accounts, sites, pins and layouts into an install that has none.

    Everything is checked in a scratch folder first, including that the key
    really decrypts what is stored; an existing database is never touched.
    """
    import shutil
    import sqlite3
    import tarfile
    import tempfile
    from contextlib import closing

    from cryptography.fernet import Fernet, InvalidToken

    from services.db import DATA_DIR

    if (DATA_DIR / "iguanaxterm.db").exists():
        print(f"{DATA_DIR} already has a database; nothing was imported. Move that\n"
              "folder away first if you mean to replace it.", file=sys.stderr)
        return 1
    DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".import-", dir=DATA_DIR) as scratch:
        work = Path(scratch)
        try:
            _collect(source, work)
        except (OSError, tarfile.TarError) as exc:
            print(f"Cannot read {source}: {exc}", file=sys.stderr)
            return 1
        if not (work / "iguanaxterm.db").is_file():
            print(f"No iguanaxterm.db in {source}.", file=sys.stderr)
            return 1
        try:
            # Opening it replays the WAL; the backup is then one whole file.
            with closing(sqlite3.connect(work / "iguanaxterm.db")) as old, \
                    closing(sqlite3.connect(work / "whole.db")) as new:
                old.backup(new)
                # Not WAL in the copy, so no -wal is left beside it; get_db()
                # turns it back on.
                new.execute("PRAGMA journal_mode = DELETE")
                columns = [row[1] for row in new.execute("PRAGMA table_info(sessions)")]
                stored = [
                    value for row in new.execute("SELECT * FROM sessions")
                    for value in row if isinstance(value, str) and value.startswith("fernet:")
                ] if columns else []
                counts = [new.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                          for table in ("users", "sessions")]
        except sqlite3.Error as exc:
            print(f"Not a usable IguanaXterm database: {exc}", file=sys.stderr)
            return 1

        key_file = work / "secret.key"
        # A server may pin its key in the environment instead of the file.
        pinned = os.environ.get("GANXTERM_SECRET_KEY", "").strip()
        if pinned:
            key_file.write_bytes(pinned.encode())
        if stored:
            if not key_file.is_file():
                print("The backup has saved passwords but no secret.key. If the server sets\n"
                      "GANXTERM_SECRET_KEY, set it here too and import again.", file=sys.stderr)
                return 1
            try:
                fernet = Fernet(key_file.read_bytes().strip())
                for value in stored:
                    fernet.decrypt(value.removeprefix("fernet:").encode())
            except (InvalidToken, ValueError):
                print("The key does not decrypt the saved passwords; nothing was imported.\n"
                      "If the server sets GANXTERM_SECRET_KEY, set it here too.", file=sys.stderr)
                return 1

        # The database last: it is what marks an install as having data.
        for origin, name in (("secret.key", "secret.key"), ("session.key", "session.key"),
                             ("whole.db", "iguanaxterm.db")):
            if (work / origin).is_file():
                os.chmod(work / origin, 0o600)
                shutil.move(work / origin, DATA_DIR / name)
    print(f"Imported {counts[0]} account(s) and {counts[1]} site(s) into {DATA_DIR}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    _load_dotenv()
    parser = argparse.ArgumentParser(prog="manage.py", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    health_cmd = commands.add_parser("health", help="exit 0 when the app answers on this machine")
    health_cmd.add_argument("--rdp", action="store_true", help="also say whether guacd (RDP) answers")
    probe_cmd = commands.add_parser("probe", help="check this container can reach host:port")
    probe_cmd.add_argument("host")
    probe_cmd.add_argument("port", type=int)
    commands.add_parser("users", help="list accounts")
    role_cmd = commands.add_parser("set-role", help="change an account's role")
    role_cmd.add_argument("username")
    role_cmd.add_argument("role", choices=["admin", "power", "user"])
    reset = commands.add_parser("reset-password", help="set a user's password")
    reset.add_argument("username")
    reset.add_argument("--create", action="store_true", help="create an administrator if missing")
    reset.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    import_cmd = commands.add_parser("import-data", help="copy a server's data into an empty install")
    import_cmd.add_argument("source", type=Path, help="a data folder, or a .tar/.tgz of the data volume")
    notice_cmd = commands.add_parser("notice", help="show, post or clear the notice everyone sees")
    notice_cmd.add_argument("message", nargs="?", default="")
    notice_cmd.add_argument("--in", dest="minutes", type=int, metavar="MINUTES",
                            help="say IguanaXterm restarts this many minutes from now")
    notice_cmd.add_argument("--clear", action="store_true", help="take the notice down")
    args = parser.parse_args(argv)
    if args.command == "notice":
        if args.clear and (args.message or args.minutes is not None):
            parser.error("--clear takes no message or time")
        return notice(args.message, args.minutes, args.clear)
    if args.command == "import-data":
        return import_data(args.source)
    if args.command == "health":
        return health(args.rdp)
    if args.command == "probe":
        return probe(args.host, args.port)
    if args.command == "users":
        return users()
    if args.command == "set-role":
        return set_role_command(args.username, args.role)
    return reset_password(args.username, args.create, args.password_stdin)


if __name__ == "__main__":
    sys.exit(main())
