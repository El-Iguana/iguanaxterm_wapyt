"""tools/updater.py (#102): what is downloaded, and going back."""
from __future__ import annotations

import base64
import functools
import hashlib
import http.server
import importlib.util
import json
import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from _asgi import http as request
from services import release_manifest

PATH = Path(__file__).resolve().parents[1] / "tools" / "updater.py"


@pytest.fixture()
def updater():
    spec = importlib.util.spec_from_file_location("updater_under_test", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def releases(updater, tmp_path, monkeypatch):
    """A release server with our own key: ``releases(version, content, ...)``."""
    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
    real = release_manifest.verify
    monkeypatch.setattr(release_manifest, "verify", lambda data, signature: real(data, signature, [public]))
    site = tmp_path / "site"

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(site)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(updater, "RELEASES", f"http://127.0.0.1:{server.server_port}")

    def publish(version: str, content: bytes = b"setup", served: bytes | None = None, signer=key) -> None:
        name = f"IguanaXterm-{version}-setup.exe"
        data = json.dumps({
            "version": version, "published": 1, "updater": 1, "image": "x/y@sha256:" + "a" * 64,
            "guacd": "x/z@sha256:" + "a" * 64,
            "files": {name: {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}}}).encode()
        for folder in (site / "latest/download", site / f"download/v{version}"):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "release.json").write_bytes(data)
            (folder / "release.json.sig").write_text(base64.b64encode(signer.sign(data)).decode())
            (folder / name).write_bytes(content if served is None else served)

    yield publish
    server.shutdown()


@pytest.fixture()
def data(tmp_path):
    """A data folder with one account, in WAL mode as the server's is."""
    folder = tmp_path / "data"
    folder.mkdir()
    db = sqlite3.connect(folder / "iguanaxterm.db")
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("CREATE TABLE users (name TEXT)")
    db.execute("INSERT INTO users VALUES ('keeper')")
    db.commit()
    db.close()
    (folder / "secret.key").write_text("the key")
    return folder


def people(folder: Path) -> list:
    db = sqlite3.connect(folder / "iguanaxterm.db")
    try:
        return [row[0] for row in db.execute("SELECT name FROM users")]
    finally:
        db.close()


def test_only_a_newer_release_is_offered(updater, releases):
    releases("2.9.0")
    assert updater.available("2.8.0")["version"] == "2.9.0"
    assert updater.available("2.9.0") is None
    assert updater.available("3.0.0") is None


def test_a_bad_signature_is_refused(updater, releases):
    releases("2.9.0", signer=Ed25519PrivateKey.generate())
    with pytest.raises(updater.UpdateError, match="can't be trusted"):
        updater.available("2.8.0")


def test_both_installers_are_fetched_and_old_ones_cleared(updater, releases, data):
    releases("2.8.0", b"old")
    releases("2.9.0", b"new")
    (data / "updates").mkdir()
    (data / "updates" / "IguanaXterm-2.1.0-setup.exe").write_bytes(b"ancient")
    plan = updater.prepare(updater.manifest(), "2.8.0", data)
    assert Path(plan["new"]).read_bytes() == b"new" and Path(plan["old"]).read_bytes() == b"old"
    assert len(list((data / "updates").iterdir())) == 2


@pytest.mark.parametrize("served", [b"evil!", b"set", b"setup and much more"])
def test_a_damaged_download_is_refused(updater, releases, data, served):
    releases("2.9.0", b"setup", served=served)
    with pytest.raises(updater.UpdateError, match="damaged"):
        updater.download(updater.manifest(), data / "updates", updater.setup_name("2.9.0"))
    assert not list((data / "updates").iterdir())


def test_no_way_back_no_update(updater, releases, data):
    releases("2.9.0")
    with pytest.raises(updater.UpdateError):
        updater.prepare(updater.manifest(), "2.8.0", data)   # 2.8.0 isn't there


def test_backups_are_whole_and_only_ours_are_cleared(updater, data):
    for name in ("2.1.0-20200101-000000", "2.2.0-20200102-000000", "2.3.0-20200103-000000", "mine"):
        (data / "backups" / name).mkdir(parents=True)
    db = sqlite3.connect(data / "iguanaxterm.db")   # still open, with a row only in the WAL
    db.execute("DELETE FROM users")
    db.execute("INSERT INTO users VALUES ('keeper')")
    db.commit()
    assert (data / "iguanaxterm.db-wal").stat().st_size
    folder = updater.back_up(data, "2.8.0")
    db.close()
    assert people(folder) == ["keeper"] and (folder / "secret.key").read_text() == "the key"
    assert sorted(p.name for p in (data / "backups").iterdir()) == [
        "2.2.0-20200102-000000", "2.3.0-20200103-000000", folder.name, "mine"]


class FakeInstall:
    """Setup that 'installs' by name, and versions that start or don't."""

    def __init__(self, data: Path, works: tuple = ("old",), setup_fails: tuple = ()) -> None:
        self.data, self.works, self.setup_fails = data, works, setup_fails
        self.installed, self.steps = "old", []

    def setup(self, installer):
        self.steps.append(f"setup {installer}")
        if installer in self.setup_fails:
            return False
        self.installed = installer
        return True

    def stop(self):
        self.steps.append("stop")

    def start(self):
        self.steps.append(f"start {self.installed}")
        if self.installed == "new":   # its migration
            db = sqlite3.connect(self.data / "iguanaxterm.db")
            db.execute("UPDATE users SET name = 'migrated'")
            db.commit()
            db.close()

    def answers(self, version):
        return self.installed in self.works and version == {"new": "2.9.0", "old": "2.8.0"}[self.installed]


@pytest.fixture()
def plan(data):
    return {"new": "new", "old": "old", "new_version": "2.9.0", "old_version": "2.8.0", "data": str(data)}


def test_an_update(updater, data, plan):
    install = FakeInstall(data, works=("new", "old"))
    updated, text = updater.finish(plan, install)
    assert updated and "2.9.0" in text
    assert install.steps == ["setup new", "start new"] and people(data) == ["migrated"]


def test_a_version_that_was_never_opened_leaves_the_data_alone(updater, data, plan, monkeypatch):
    monkeypatch.setattr(updater, "restore", lambda *_args: 1 / 0)   # a full disk, say
    install = FakeInstall(data, setup_fails=("new",))
    updated, text = updater.finish(plan, install)
    assert not updated and "2.8.0 is back" in text and updater.is_over(updated, "2.8.0", plan)
    assert install.steps == ["setup new", "stop", "setup old", "start old"] and people(data) == ["keeper"]


def test_trying_again_makes_no_second_copy(updater, data, plan, monkeypatch):
    plan["backup"] = str(updater.back_up(data, "2.8.0"))
    real = updater.restore
    monkeypatch.setattr(updater, "restore", lambda *_args: 1 / 0)
    assert "couldn't be put back" in updater.undo(plan, FakeInstall(data))
    assert not updater.is_over(False, "2.8.0", plan)
    monkeypatch.setattr(updater, "restore", real)
    again = json.loads(updater.pending_file(data).read_text())
    assert "2.8.0 is back" in updater.undo(again, FakeInstall(data))
    assert len(list((data / "backups").glob("replaced-*"))) == 1


def test_going_back_restores_the_data(updater, data, plan):
    install = FakeInstall(data)
    updated, text = updater.finish(plan, install)
    assert not updated and "2.8.0 is back" in text
    record = json.loads(updater.pending_file(data).read_text())   # for a start after a cut-off update
    assert people(Path(record["backup"])) == ["keeper"]
    assert install.steps[-3:] == ["stop", "setup old", "start old"]
    assert people(data) == ["keeper"]


def test_when_going_back_fails_the_data_is_back_and_it_says_what_to_do(updater, data, plan):
    updated, text = updater.finish(plan, FakeInstall(data, works=(), setup_fails=("old",)))
    assert not updated and str(data / "backups") in text and "run this installer" in text
    assert people(data) == ["keeper"]


def test_when_the_data_cannot_go_back_the_old_version_is_not_started(updater, data, plan, monkeypatch):
    monkeypatch.setattr(updater, "restore", lambda *_args: 1 / 0)
    install = FakeInstall(data)
    updated, text = updater.finish(plan, install)
    assert not updated and install.steps[-1] == "stop" and "couldn't be put back" in text
    assert updater.pending_file(data).exists()   # so the next start offers it again


def test_undoing_later_keeps_what_was_saved_since(updater, data, plan):
    plan["backup"] = str(updater.back_up(data, "2.8.0"))
    db = sqlite3.connect(data / "iguanaxterm.db")
    db.execute("UPDATE users SET name = 'saved since'")
    db.commit()
    db.close()
    install = FakeInstall(data)
    text = updater.undo(plan, install)
    assert people(data) == ["keeper"] and install.steps == ["stop", "setup old", "start old"]
    kept, = (data / "backups").glob("replaced-*")
    assert people(kept) == ["saved since"] and str(kept) in text


def test_an_empty_backup_never_replaces_anything(updater, data):
    backup = updater.back_up(data, "2.8.0")
    (backup / "secret.key").write_text("")   # a power cut before it was on disk
    updater.restore(backup, data)
    assert (data / "secret.key").read_text() == "the key"
    (data / "secret.key").write_text("")   # neither has one: say so
    with pytest.raises(OSError, match="so is the one in use"):
        updater.restore(backup, data)
    (backup / "iguanaxterm.db").write_bytes(b"")
    with pytest.raises(OSError, match="is empty"):
        updater.restore(backup, data)
    assert people(data) == ["keeper"]


def test_a_read_only_key_is_no_obstacle(updater, data):
    (data / "secret.key").chmod(0o400)
    backup = updater.back_up(data, "2.8.0")
    updater.keep_current(data)
    updater.restore(backup, data)
    assert (backup / "secret.key").read_text() == "the key"
    for key in [data / "secret.key", *data.glob("backups/*/secret.key")]:
        key.chmod(0o600)   # so Windows can clean up


def test_a_damaged_install_has_no_version(updater, tmp_path):
    about = tmp_path / "appcode" / "services" / "about.py"
    assert updater.version_in(tmp_path) == ""
    about.parent.mkdir(parents=True)
    about.write_text("")   # a power cut
    assert updater.version_in(tmp_path) == ""


@pytest.mark.skipif(sys.platform == "win32", reason="the Linux desktop app")
def test_swapping_folders(updater, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "updater", updater)
    spec = importlib.util.spec_from_file_location("desktop_update", PATH.parents[1] / "desktop" / "update.py")
    desktop = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(desktop)

    def make(folder: Path, version: str) -> None:
        (folder / "appcode/services").mkdir(parents=True)
        (folder / "appcode/services/about.py").write_text(f'VERSION = "{version}"\n')
        (folder / desktop.MARKER).write_text("")

    prefix = tmp_path / "app"
    plan = {"app": str(prefix), "args": [], "data": str(tmp_path), "old_version": "1.0.0"}
    for exchange_works in (True, False):
        if not exchange_works:
            monkeypatch.setattr(desktop.ctypes, "CDLL", lambda *_args, **_kwargs: object())
        make(prefix, "1.0.0")
        make(desktop.beside(prefix, "next"), "2.0.0")
        install = desktop.Install(plan)
        assert install.setup("new") and desktop.version(prefix) == "2.0.0"
        (prefix / "appcode/services/about.py").write_text("")   # damaged
        assert install.setup("old") and desktop.version(prefix) == "1.0.0"
        # Ended between two renames: nothing is installed.
        prefix.rename(desktop.beside(prefix, "swap"))
        assert install.setup("old") and desktop.version(prefix) == "1.0.0"
        # Or the new one is in place already, and the old one still in "swap".
        prefix.rename(desktop.beside(prefix, "swap"))
        make(prefix, "2.0.0")
        assert install.setup("old") and desktop.version(prefix) == "1.0.0"
        for folder in list(tmp_path.iterdir()):
            desktop.shutil.rmtree(folder)

    make(prefix, "1.0.0")   # and a swap that fails half way is put right
    with pytest.raises(OSError):
        desktop.exchange(prefix, tmp_path / "missing")
    assert desktop.version(prefix) == "1.0.0"


def test_the_way_back_stays_until_it_is_over(updater, plan):
    assert updater.is_over(True, "2.9.0", plan) and updater.is_over(False, "2.8.0", plan)
    assert not updater.is_over(False, "2.9.0", plan) and not updater.is_over(False, "", plan)


def test_a_half_done_install_can_still_be_replaced(updater, tmp_path):
    updater.Install(tmp_path / "gone", tmp_path).stop()   # no python.exe: says so, doesn't raise


def test_a_damaged_database_leaves_no_backup(updater, data):
    (data / "iguanaxterm.db").write_bytes(b"not a database, but long enough to look at" * 100)
    with pytest.raises(updater.UpdateError):
        updater.back_up(data, "2.8.0")
    assert not list((data / "backups").iterdir())


def test_a_release_that_needs_a_newer_updater_is_not_offered(updater, releases, monkeypatch):
    releases("2.9.0")
    monkeypatch.setattr(updater, "UPDATER", 0)
    with pytest.raises(updater.UpdateError, match="run it over this one"):
        updater.available("2.8.0")


def test_a_reply_that_is_not_http_is_explained(updater, monkeypatch):
    import http.client

    def answers(*_args, **_kwargs):
        raise http.client.BadStatusLine("<html>")

    monkeypatch.setattr(updater.urllib.request, "urlopen", answers)
    with pytest.raises(updater.UpdateError, match="Couldn't reach"):
        updater.manifest()


def test_no_backup_no_update(updater, data, plan, monkeypatch):
    def fails(*_args):
        raise updater.UpdateError("The backup failed (disk full).")

    monkeypatch.setattr(updater, "back_up", fails)
    install = FakeInstall(data)
    updated, text = updater.finish(plan, install)
    assert not updated and "wasn't updated" in text and install.steps == ["start old"]


def test_the_helper_needs_only_the_standard_library():
    import ast

    tree = ast.parse(PATH.read_text(encoding="utf-8"))
    names = {alias.name.split(".")[0] for node in tree.body if isinstance(node, ast.Import) for alias in node.names}
    names |= {node.module.split(".")[0] for node in tree.body if isinstance(node, ast.ImportFrom)}
    assert names <= set(sys.stdlib_module_names)


# ── what the launcher may ask the server ─────────────────────────────────────


def test_local_status_needs_the_token(monkeypatch):
    from fastapi import FastAPI

    from services import local_control

    app = FastAPI()
    app.include_router(local_control.router)
    monkeypatch.setenv("GANXTERM_LOCAL_TOKEN", "s3cret")
    status, body = request(app, "GET", "/local/status", {local_control.HEADER: "s3cret"})
    assert status == 200 and body["connections"] == 0
    assert request(app, "GET", "/local/status", {local_control.HEADER: "wrong"})[0] == 404
    assert request(app, "GET", "/local/status")[0] == 404
    monkeypatch.delenv("GANXTERM_LOCAL_TOKEN")
    assert request(app, "GET", "/local/status", {local_control.HEADER: ""})[0] == 404



def test_a_copy_that_fails_gives_its_room_back(updater, tmp_path, monkeypatch):
    (tmp_path / "a").write_text("data")

    def _full(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(updater.shutil, "copyfileobj", _full)
    with pytest.raises(OSError, match="No space"):
        updater._copy(tmp_path / "a", tmp_path / "b")
    assert [p.name for p in tmp_path.iterdir()] == ["a"]


def test_a_second_helper_never_starts(updater, data, plan, monkeypatch):
    updater.note(plan)
    monkeypatch.setattr(updater, "helper_running", lambda found: found["pid"] == os.getpid())
    monkeypatch.setattr(updater.subprocess, "Popen", lambda *_a, **_k: pytest.fail("started"))
    with pytest.raises(updater.UpdateError, match="updated already"):
        updater.hand_over(plan, [])
