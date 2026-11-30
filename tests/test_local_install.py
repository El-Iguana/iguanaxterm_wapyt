"""The local install: ``manage.py import-data`` and what desktop/ pins."""
from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[1]


def make_data(folder: Path, key: bytes | None = None, with_key: bool = True) -> bytes:
    folder.mkdir()
    key = key or Fernet.generate_key()
    conn = sqlite3.connect(folder / "iguanaxterm.db")
    conn.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT);"
        "CREATE TABLE sessions (id INTEGER PRIMARY KEY, name TEXT, password TEXT);"
        "INSERT INTO users (username) VALUES ('ana');"
    )
    conn.execute("INSERT INTO sessions (name, password) VALUES ('nas', ?)",
                 ("fernet:" + Fernet(key).encrypt(b"hunter2").decode(),))
    conn.commit()
    conn.close()
    if with_key:
        (folder / "secret.key").write_bytes(key)
    return key


def run_import(source: Path, target: Path, **env: str) -> subprocess.CompletedProcess:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GANXTERM_")}
    # Set, not removed: manage.py fills unset variables from a checkout's .env.
    clean["GANXTERM_SECRET_KEY"] = ""
    return subprocess.run(
        [sys.executable, str(ROOT / "manage.py"), "import-data", str(source)],
        env={**clean, "GANXTERM_DATA_DIR": str(target), **env}, capture_output=True, text=True,
    )


def password_in(target: Path) -> bytes:
    conn = sqlite3.connect(target / "iguanaxterm.db")
    value = conn.execute("SELECT password FROM sessions").fetchone()[0]
    conn.close()
    return Fernet((target / "secret.key").read_bytes()).decrypt(value.removeprefix("fernet:").encode())


@pytest.mark.parametrize("prefix", ["", "./"])
def test_a_backup_archive_imports(tmp_path, prefix):
    make_data(tmp_path / "src")
    with tarfile.open(tmp_path / "b.tgz", "w:gz") as archive:
        for path in (tmp_path / "src").iterdir():
            archive.add(path, arcname=prefix + path.name)
    result = run_import(tmp_path / "b.tgz", tmp_path / "dst")
    assert result.returncode == 0, result.stderr
    assert "1 account(s) and 1 site(s)" in result.stdout
    assert password_in(tmp_path / "dst") == b"hunter2"
    assert not list((tmp_path / "dst").glob(".import-*"))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_imported_files_are_private(tmp_path):
    make_data(tmp_path / "src")
    assert run_import(tmp_path / "src", tmp_path / "dst").returncode == 0
    for name in ("iguanaxterm.db", "secret.key"):
        assert (tmp_path / "dst" / name).stat().st_mode & 0o077 == 0


def test_rows_still_in_the_wal_come_across(tmp_path):
    make_data(tmp_path / "src")
    conn = sqlite3.connect(tmp_path / "src" / "iguanaxterm.db")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("INSERT INTO users (username) VALUES ('ben')")
    conn.commit()
    try:  # still open: ben is only in the -wal
        result = run_import(tmp_path / "src", tmp_path / "dst")
    finally:
        conn.close()
    assert "2 account(s)" in result.stdout, result.stderr


def test_an_existing_database_is_never_touched(tmp_path):
    make_data(tmp_path / "src")
    make_data(tmp_path / "dst")
    before = {p.name: p.read_bytes() for p in (tmp_path / "dst").iterdir()}
    assert run_import(tmp_path / "src", tmp_path / "dst").returncode == 1
    assert {p.name: p.read_bytes() for p in (tmp_path / "dst").iterdir()} == before


def test_the_wrong_key_imports_nothing(tmp_path):
    make_data(tmp_path / "src")
    (tmp_path / "src" / "secret.key").write_bytes(Fernet.generate_key())
    assert run_import(tmp_path / "src", tmp_path / "dst").returncode == 1
    assert not list((tmp_path / "dst").iterdir())


def test_a_key_pinned_in_the_environment(tmp_path):
    key = make_data(tmp_path / "src", with_key=False)
    assert run_import(tmp_path / "src", tmp_path / "dst").returncode == 1
    result = run_import(tmp_path / "src", tmp_path / "dst", GANXTERM_SECRET_KEY=key.decode())
    assert result.returncode == 0, result.stderr
    assert password_in(tmp_path / "dst") == b"hunter2"


def test_only_the_data_files_leave_the_archive(tmp_path):
    make_data(tmp_path / "src")
    (tmp_path / "evil").write_text("x")
    with tarfile.open(tmp_path / "b.tar", "w") as archive:
        for path in (tmp_path / "src").iterdir():
            archive.add(path, arcname=path.name)
        archive.add(tmp_path / "evil", arcname="../escaped")
    assert run_import(tmp_path / "b.tar", tmp_path / "dst").returncode == 0
    assert not (tmp_path / "escaped").exists()
    assert {p.name for p in (tmp_path / "dst").iterdir()} == {"iguanaxterm.db", "secret.key"}


def test_not_a_backup(tmp_path):
    (tmp_path / "x.tgz").write_text("nope")
    assert run_import(tmp_path / "x.tgz", tmp_path / "dst").returncode == 1


def test_the_desktop_app_runs_the_guacd_compose_runs():
    pattern = r"docker\.io/guacamole/guacd:\S+@sha256:[0-9a-f]{64}"
    wanted = re.search(pattern, (ROOT / "compose.yaml").read_text(encoding="utf-8")).group()
    assert re.search(pattern, (ROOT / "desktop" / "main.js").read_text(encoding="utf-8")).group() == wanted
