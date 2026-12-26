#!/usr/bin/env python3
"""
The Linux desktop app's update, for real (#100): installs, updates, goes back.

    uv run --no-project --python 3.13 python tools/linux/package.py --out /some/dir
    uv run --no-sync python tests/desktop/update_smoke.py /some/dir

Needs Xvfb, and nothing of yours: home, data and install are in a scratch
folder. From the package come 9.0.0, a good 9.0.1 and a 9.0.2 that damages the
database and never starts. They trust a key made here and fetch from a server
here; everything else is what ships. ``--update-yes`` stands in for a click on
"Update now", which a test can't make in a native dialog.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import http.server
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from playwright.sync_api import sync_playwright

BROKEN = '''import os, sqlite3
db = sqlite3.connect(os.path.join(os.environ["GANXTERM_DATA_DIR"], "iguanaxterm.db"))
db.execute("DROP TABLE marker"); db.commit()
raise SystemExit("broken on purpose")
'''
START = time.monotonic()
failed = []


def check(what: str, ok: bool, detail: object = "") -> None:
    print(f"{time.monotonic() - START:4.0f}s {'PASS' if ok else 'FAIL'} {what}", flush=True)
    if not ok:
        failed.append(what)
        print(detail, flush=True)


def variant(source: Path, version: str, work: Path, site: str, public: str, service: str | None) -> Path:
    folder = work / "variants" / f"IguanaXterm-{version}"
    shutil.copytree(source, folder, symlinks=True)

    def edit(name: str, pattern: str, value: str) -> None:
        path = folder / name
        text, count = re.subn(pattern, lambda _m: value, path.read_text(encoding="utf-8"), count=1, flags=re.M | re.S)
        assert count == 1, (name, pattern)
        path.write_text(text, encoding="utf-8")

    edit("appcode/services/about.py", r'^VERSION = "[^"]+"', f'VERSION = "{version}"')
    edit("appcode/services/release_manifest.py", r"^PUBLIC_KEYS\b[^=]*= \(.*?\)$", f'PUBLIC_KEYS = ("{public}",)')
    edit("updater.py", r'^RELEASES = "[^"]+"', f'RELEASES = "{site}"')
    if service:
        (folder / "service.py").write_text(service, encoding="utf-8")
    target = work / f"IguanaXterm-{version}-linux-x86_64.tar.gz"
    subprocess.run(["tar", "-I", "gzip -1", "-cf", target, "-C", folder.parent, folder.name], check=True)
    return target


def main() -> int:
    packages = Path(sys.argv[1])
    app_package, = packages.glob("IguanaXterm-*-linux-x86_64.tar.gz")
    electron, = packages.glob("electron-*-linux-x64.tar.gz")
    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
    with tempfile.TemporaryDirectory(prefix="ix-update-", ignore_cleanup_errors=True) as scratch:
        work = Path(scratch)
        site, home, data = work / "site", work / "home", work / "data"
        for folder in (site, home, work / "run"):
            folder.mkdir()
        prefix = home / ".local/lib/iguanaxterm"

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *_args):
                pass

        web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(site)))
        threading.Thread(target=web.serve_forever, daemon=True).start()
        where = f"http://127.0.0.1:{web.server_port}"
        subprocess.run(["tar", "-xf", app_package, "-C", work], check=True)
        source, = work.glob("IguanaXterm-*")
        with ThreadPoolExecutor(3) as pool:
            built = dict(pool.map(
                lambda item: (item[0], variant(source, item[0], work, where, public, item[1])),
                (("9.0.0", None), ("9.0.1", None), ("9.0.2", BROKEN))))

        def release(version: str, damaged: bool = False, signer=key) -> None:
            files = {path.name: {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "size": path.stat().st_size}
                     for path in (built[version], electron)}
            manifest = json.dumps({
                "version": version, "published": int(time.time()), "updater": 1, "files": files,
                "image": "x/y@sha256:" + "a" * 64, "guacd": "x/z@sha256:" + "a" * 64}).encode()
            for folder in (site / "latest/download", site / f"download/v{version}"):
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "release.json").write_bytes(manifest)
                (folder / "release.json.sig").write_text(base64.b64encode(signer.sign(manifest)).decode())
            folder = site / f"download/v{version}"
            content = built[version].read_bytes()
            (folder / built[version].name).write_bytes(content[: len(content) // 2] if damaged else content)
            if not (folder / electron.name).exists():
                (folder / electron.name).symlink_to(electron.resolve())

        read, write = os.pipe()
        xvfb = subprocess.Popen(["Xvfb", "-displayfd", str(write), "-screen", "0", "1400x900x24", "-nolisten", "tcp"],
                                pass_fds=[write], stderr=subprocess.DEVNULL)
        os.close(write)
        display = os.read(read, 16).decode().strip()
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("GANXTERM_", "IGUANAXTERM_", "XDG_DATA", "XDG_CONFIG")) and k != "WAYLAND_DISPLAY"}
        # No guacd: with another home, Podman would download it again.
        env.update(HOME=str(home), DISPLAY=f":{display}", GANXTERM_DATA_DIR=str(data), GANXTERM_GUACD="",
                   GANXTERM_DOWNLOAD_DIR=str(work / "downloads"))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            cdp = probe.getsockname()[1]

        def installed() -> str:
            text = (prefix / "appcode/services/about.py").read_text(encoding="utf-8")
            return re.search(r'^VERSION = "(.+)"', text, re.M).group(1)

        def marker() -> str:
            db = sqlite3.connect(data / "iguanaxterm.db")
            try:
                return db.execute("SELECT note FROM marker").fetchone()[0]
            except sqlite3.Error as exc:
                return str(exc)
            finally:
                db.close()

        def page_url() -> str:
            """The window's page, once there is one."""
            for _ in range(300):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{cdp}/json/list", timeout=2) as response:
                        for target in json.load(response):
                            if "/iguanaxterm" in target.get("url", ""):
                                return target["url"]
                except (OSError, ValueError):
                    pass
                time.sleep(0.2)
            return ""

        def ask(pw) -> None:
            """What the link in About does."""
            page_url()
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp}")
            page = next(p for c in browser.contexts for p in c.pages if "/iguanaxterm" in p.url)
            page.wait_for_load_state()
            page.evaluate("window.open('iguanaxterm-app://update')")
            browser.close()

        def outcome() -> dict:
            result = data / "updates/result.json"
            for _ in range(600):
                if result.exists():
                    return json.loads(result.read_text(encoding="utf-8"))
                time.sleep(0.1)
            return {"updated": None, "message": "no result"}

        def logs() -> str:
            return "\n".join(path.read_text(errors="replace")[-3000:]
                             for path in (data / "logs/update.log", work / "electron.log") if path.exists())

        def updater(command: str) -> dict:
            run = subprocess.run([prefix / ".venv/bin/python", prefix / "desktop/update.py", command],
                                 env=env, capture_output=True, text=True)
            return json.loads(run.stdout.splitlines()[-1]) if run.stdout else {"error": run.stderr}

        def leftovers() -> list:
            """The helper tidies up after it has said how it went, so allow it a while."""
            for _ in range(150):
                found = [p.name for p in prefix.parent.iterdir() if p != prefix]
                if not found:
                    break
                time.sleep(0.1)
            return found

        def electrons() -> list[int]:
            found = []
            for link in Path("/proc").glob("[0-9]*/exe"):
                try:
                    if os.readlink(link).startswith(str(work)):
                        found.append(int(link.parent.name))
                except OSError:
                    pass
            return found

        try:
            release("9.0.0")
            run = subprocess.run([work / "variants/IguanaXterm-9.0.0/install.sh"], env=env,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True)
            entry = home / ".local/share/applications/iguanaxterm.desktop"
            check("the package installs, with a menu entry",
                  run.returncode == 0 and installed() == "9.0.0" and str(prefix) in entry.read_text(), run.stderr)

            def open_app(port: int = cdp) -> None:
                with open(work / "electron.log", "w") as log:
                    subprocess.Popen([prefix / "desktop/node_modules/electron/dist/electron", prefix / "desktop",
                                      "--ozone-platform=x11", f"--user-data-dir={work / 'profile'}", "--update-yes",
                                      f"--remote-debugging-port={port}"], env=env, stdout=log, stderr=log,
                                     start_new_session=True)

            open_app()
            check("it starts", bool(page_url()), logs())
            db = sqlite3.connect(data / "iguanaxterm.db")
            db.execute("CREATE TABLE marker (note TEXT)")
            db.execute("INSERT INTO marker VALUES ('kept')")
            db.commit()
            db.close()

            check("nothing newer: says so", updater("check") == {"version": None, "current": "9.0.0"})
            release("9.0.1", signer=Ed25519PrivateKey.generate())
            check("a bad signature is refused", "can't be trusted" in updater("check").get("error", ""))
            release("9.0.1", damaged=True)
            said = updater("prepare")
            check("a download cut off half way changes nothing",
                  "damaged" in said.get("error", "") and installed() == "9.0.0" and not leftovers(), (said, leftovers()))

            with sync_playwright() as pw:
                release("9.0.1")
                ask(pw)
                said = outcome()
                check("asked from the page, an update goes through",
                      said["updated"] is True and installed() == "9.0.1" and bool(page_url()), f"{said}\n{logs()}")
                check("... with the data, and nothing left over", marker() == "kept" and not leftovers(),
                      (marker(), leftovers()))
                (data / "updates/result.json").unlink(missing_ok=True)

                release("9.0.2")
                ask(pw)
                said = outcome()
                check("a version that doesn't start is undone",
                      said["updated"] is False and "is back" in said["message"] and installed() == "9.0.1"
                      and bool(page_url()), f"{said}\n{logs()}")
                check("... with the data it destroyed, and nothing left over", marker() == "kept" and not leftovers(),
                      (marker(), leftovers()))
                # Cut off: the helper is killed once the broken version is in place.
                (data / "updates/result.json").unlink(missing_ok=True)
                ask(pw)
                plan = data / "updates/pending.json"
                for _ in range(600):
                    if installed() == "9.0.2":
                        break
                    time.sleep(0.05)
                os.kill(json.loads(plan.read_text())["pid"], signal.SIGKILL)
                for _ in range(100):
                    if not electrons():
                        break
                    time.sleep(0.1)
                open_app()   # from the menu, say
                said = outcome()
                check("an update that was cut off is undone at the next start",
                      said["updated"] is False and "is back" in said["message"] and installed() == "9.0.1"
                      and bool(page_url()) and marker() == "kept", f"{said}\n{logs()}")
                check("... and what it replaced is kept", len(list((data / "backups").glob("replaced-*"))) == 1)
                check("... and nothing is left over", not leftovers() and not plan.exists(), leftovers())
                for pid in electrons():
                    os.kill(pid, signal.SIGTERM)
                while electrons():
                    time.sleep(0.1)

                # The helper is ended, but the version works: nothing may undo it later.
                plan.write_text(json.dumps({"pid": 2 ** 22, "backup": str(data), "old_version": "9.0.0"}))
                env["IGUANAXTERM_READY"] = str(data / "updates/ready.json")
                (data / "updates/result.json").unlink(missing_ok=True)
                open_app()
                page_url()
                del env["IGUANAXTERM_READY"]
                for _ in range(100):
                    if not plan.exists():
                        break
                    time.sleep(0.1)
                check("a version that works ends the update, helper or not", not plan.exists(), logs())
                for pid in electrons():
                    os.kill(pid, signal.SIGTERM)
                while electrons():
                    time.sleep(0.1)

                fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "update.py"])
                plan.write_text(json.dumps({"pid": fake.pid}))
                open_app(0)   # a port of its own: it stays open
                time.sleep(4)
                check("opened during an update, it waits",
                      "is being updated" in (work / "electron.log").read_text() and plan.exists())
                # That one still shows its box; the copy the helper starts must get through.
                fake.kill()
                plan.unlink()
                open_app()
                check("... without keeping the new version from opening", bool(page_url()), logs())
                check("the data folder is private", data.stat().st_mode & 0o077 == 0)
                backups = list((data / "backups").iterdir())
                check("the backups are private", len(backups) == 4
                      and all(b.stat().st_mode & 0o077 == 0 for b in backups), backups)
        finally:
            for pid in electrons():   # only what runs from the scratch folder
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            for _ in range(50):
                if not electrons():
                    break
                time.sleep(0.2)
            check("quitting leaves nothing running", not electrons(), electrons())
            xvfb.terminate()
            web.shutdown()
    print("ALL PASS" if not failed else "FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
