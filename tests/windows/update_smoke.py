#!/usr/bin/env python3
"""
The Windows update, for real (#102): installs, updates, and goes back.

    python tools/windows/build.py                  # the bundle this reuses
    python tests/windows/update_smoke.py           # Windows, Inno Setup

For CI or a throwaway Windows account: it installs over, and uninstalls, this
account's IguanaXterm, and refuses to start when there is already data.

Three setups are built from the bundle: 9.0.0, a good 9.0.1 and a 9.0.2 that
damages the database and never starts. They trust a key made here and fetch
from a server here; everything else is what ships.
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
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "build" / "windows" / "bundle"
LOCAL = Path(os.environ["LOCALAPPDATA"])
APP, DATA = LOCAL / "Programs" / "IguanaXterm", LOCAL / "IguanaXterm"
RESULT = DATA / "updates" / "result.json"
SILENT = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
BROKEN = '''import os, sqlite3
db = sqlite3.connect(os.path.join(os.environ["GANXTERM_DATA_DIR"], "iguanaxterm.db"))
db.execute("DROP TABLE marker"); db.commit()
raise SystemExit("broken on purpose")
'''
failed = []


def check(what: str, ok: bool, detail: object = "") -> None:
    print(("PASS " if ok else "FAIL ") + what, flush=True)
    if not ok:
        failed.append(what)
        print(detail, flush=True)


def iscc() -> str:
    for base in (os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", "")):
        path = Path(base) / "Inno Setup 6" / "ISCC.exe"
        if path.exists():
            return str(path)
    sys.exit("Inno Setup 6 not found")


def build(version: str, work: Path, site: str, public: str, service: str | None = None) -> Path:
    bundle = work / version
    shutil.copytree(BUNDLE, bundle)
    app = bundle / "app"

    def edit(path: Path, pattern: str, value: str) -> None:
        text, count = re.subn(pattern, lambda _m: value, path.read_text(encoding="utf-8"), count=1, flags=re.M | re.S)
        assert count == 1, (path, pattern)
        path.write_text(text, encoding="utf-8")

    edit(app / "appcode/services/about.py", r'^VERSION = "[^"]+"', f'VERSION = "{version}"')
    edit(app / "appcode/services/release_manifest.py", r"^PUBLIC_KEYS\b[^=]*= \(.*?\)$", f'PUBLIC_KEYS = ("{public}",)')
    edit(app / "updater.py", r'^RELEASES = "[^"]+"', f'RELEASES = "{site}"')
    if service:
        (app / "service.py").write_text(service, encoding="utf-8")
    subprocess.run([iscc(), "/Qp", f"/DAppVersion={version}", f"/DBundleDir={bundle}", "/DPack=zip/1",
                    f"/DOutputDir={work}", f"/DIconFile={ROOT / 'tools/windows/iguanaxterm.ico'}",
                    str(ROOT / "tools/windows/iguanaxterm.iss")], check=True)
    return work / f"IguanaXterm-{version}-setup.exe"


def launcher(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(APP / "python/python.exe"), str(APP / "app/iguanaxterm_launcher.py"), *args],
                          capture_output=True, text=True, timeout=300)


def installed() -> str:
    text = (APP / "app/appcode/services/about.py").read_text(encoding="utf-8")
    return re.search(r'^VERSION = "(.+)"', text, re.M).group(1)


def marker() -> str:
    db = sqlite3.connect(DATA / "iguanaxterm.db")
    try:
        return db.execute("SELECT note FROM marker").fetchone()[0]
    except sqlite3.Error as exc:
        return str(exc)
    finally:
        db.close()


def update() -> dict:
    RESULT.unlink(missing_ok=True)
    asked = launcher("--update", "--yes")
    if asked.returncode != 0:
        return {"updated": None, "message": asked.stdout + asked.stderr}
    deadline = time.monotonic() + 420
    while time.monotonic() < deadline and not RESULT.exists():
        time.sleep(0.5)
    time.sleep(0.5)
    return json.loads(RESULT.read_text(encoding="utf-8")) if RESULT.exists() else {"updated": None, "message": "no end"}


def logs() -> str:
    return "\n".join(f"--- {p.name}\n{p.read_text(encoding='utf-8', errors='replace')[-3000:]}"
                     for p in sorted((DATA / "logs").glob("*.log")))


def main() -> int:
    if (DATA / "iguanaxterm.db").exists() or APP.exists():
        sys.exit("IguanaXterm is installed here already: this test would replace it")
    os.environ["GANXTERM_LAUNCHER_QUIET"] = "1"
    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        work = Path(scratch)
        site = work / "site"
        site.mkdir()

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *_args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(site)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        where = f"http://127.0.0.1:{server.server_port}"
        with ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(build, version, work, where, public, service)
                    for version, service in (("9.0.0", None), ("9.0.1", None), ("9.0.2", BROKEN))]
            setups = {job.result().name.split("-")[1]: job.result() for job in jobs}

        def release(version: str, damaged: bool = False) -> None:
            content = setups[version].read_bytes()
            data = json.dumps({
                "version": version, "published": int(time.time()), "updater": 1,
                "image": "x/y@sha256:" + "a" * 64, "guacd": "x/z@sha256:" + "a" * 64,
                "files": {setups[version].name: {"sha256": hashlib.sha256(content).hexdigest(),
                                                 "size": len(content)}}}).encode()
            for folder in (site / "latest/download", site / f"download/v{version}"):
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "release.json").write_bytes(data)
                (folder / "release.json.sig").write_text(base64.b64encode(key.sign(data)).decode())
            (site / f"download/v{version}" / setups[version].name).write_bytes(
                content[:-1] + b"?" if damaged else content)

        subprocess.run([str(setups["9.0.0"]), *SILENT, "/CURRENTUSER"], check=True)
        release("9.0.0")
        subprocess.Popen([str(APP / "python/pythonw.exe"), str(APP / "app/iguanaxterm_launcher.py"),
                          "--no-browser", "--no-tray"])
        for _ in range(240):
            if launcher("--status").returncode == 0:
                break
            time.sleep(0.5)
        db = sqlite3.connect(DATA / "iguanaxterm.db")
        db.execute("CREATE TABLE marker (note TEXT)")
        db.execute("INSERT INTO marker VALUES ('kept')")
        db.commit()
        db.close()
        check("9.0.0 is installed and running", installed() == "9.0.0" and launcher("--status").returncode == 0, logs())
        state = json.loads((DATA / "launcher.json").read_text())
        counted = subprocess.run([str(APP / "python/python.exe"), "-c",
                                  "import iguanaxterm_launcher as l, urllib.request as u, json; s = l.read_state(); "
                                  "r = u.Request(f\"http://{l.HOST}:{s['port']}/local/status\", "
                                  "headers={'X-IguanaXterm-Local': s['token']}); print(json.load(u.urlopen(r)))"],
                                 capture_output=True, text=True)
        check("the launcher can ask what is connected", "'connections': 0" in counted.stdout, counted.stderr)
        check("nothing newer: nothing happens", update()["updated"] is None and installed() == "9.0.0")

        release("9.0.1", damaged=True)
        said = update()
        check("a damaged download changes nothing",
              "damaged" in said["message"] and installed() == "9.0.0"
              and json.loads((DATA / "launcher.json").read_text()) == state, said)

        release("9.0.1")
        said = update()
        check("an update goes through", said["updated"] is True and installed() == "9.0.1"
              and launcher("--status").returncode == 0, f"{said}\n{logs()}")
        check("... with the data", marker() == "kept", marker())

        release("9.0.2")
        said = update()
        check("a version that doesn't start is undone", said["updated"] is False and "is back" in said["message"]
              and installed() == "9.0.1" and launcher("--status").returncode == 0, f"{said}\n{logs()}")
        check("... with the data it destroyed", marker() == "kept", marker())

        # Cut off: the helper is ended once the broken version is in place.
        RESULT.unlink(missing_ok=True)
        record = DATA / "updates" / "pending.json"
        asked = launcher("--update", "--yes")
        for _ in range(1200):
            try:
                if "no such table" in marker():   # it has run, so setup is done
                    break
            except OSError:
                pass
            time.sleep(0.05)
        python = str(APP / "python/python.exe")
        sys.path.insert(0, str(ROOT / "tools"))
        import updater   # here, not with the Python that setup replaces

        pid = json.loads(record.read_text())["pid"]
        alive = updater.helper_running({"pid": pid})
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        check("the helper is recognised while it runs", alive and not updater.helper_running({"pid": os.getpid()}),
              f"{asked}\n{alive}")
        give_up = updater.claim()
        try:
            updater.claim()
            second = "started"
        except updater.UpdateError as exc:
            second = str(exc)
        give_up()
        updater.claim()()   # free again
        check("two updates can't start at once", second == updater.BUSY, second)
        time.sleep(2)
        # What a failed start does, with a Yes in its dialog.
        undo = subprocess.run([python, "-c", "import iguanaxterm_launcher as l; l.confirm = lambda text: True; "
                               "print(l.undo_interrupted_update())"], capture_output=True, text=True)
        for _ in range(1200):
            if RESULT.exists():
                break
            time.sleep(0.1)
        time.sleep(0.5)
        said = json.loads(RESULT.read_text(encoding="utf-8")) if RESULT.exists() else {"message": "no end"}
        check("an update that was cut off can be undone later", "is back" in said["message"]
              and installed() == "9.0.1" and launcher("--status").returncode == 0, f"{undo}\n{said}\n{logs()}")
        check("... with the data, and the record gone", marker() == "kept" and not record.exists(), marker())
        launcher("--stop")
        server.shutdown()
    print("ALL PASS" if not failed else "FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
