"""
Updating an install on someone's own computer: the Windows one (#102), and what
the Linux desktop app (#100, ``desktop/update.py``) shares with it. On Windows,
``launcher.py`` calls this from the tray menu; a web request never can.

1. :func:`available` fetches the latest release's signed ``release.json``.
2. :func:`prepare` downloads that version's ``setup.exe`` *and the running
   version's*, and checks both against signed manifests.
3. :func:`hand_over` starts this file again, as a helper, with a copy of Python
   outside the install folder: setup is about to replace the one we run in.
4. The helper (:func:`finish`) waits for IguanaXterm to be gone, backs up the
   data, runs setup and starts the new version. If that doesn't answer, it reinstalls the old version
   and puts the backup back, since a newer version may have changed the database.

The helper has the standard library only. Everything lives in ``updates`` and
``backups`` in the data folder, which is private to this Windows account.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
RELEASES = "https://github.com/El-Iguana/iguanaxterm_wapyt/releases"
# What this updater can install: see release_manifest.UPDATER.
UPDATER = 1
KEEP = 3
DATA_FILES = ("iguanaxterm.db", "secret.key", "session.key")
IS_WINDOWS = sys.platform == "win32"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SETUP_TIMEOUT = 15 * 60
START_TIMEOUT = 180


class UpdateError(Exception):
    """Why an update can't go on, in words for the person."""


BUSY = "IguanaXterm is being updated already. It opens by itself when that is done."


# ── before: in the launcher ──────────────────────────────────────────────────


def _fetch(url: str, limit: int) -> bytes:
    if not url.startswith(RELEASES):
        raise UpdateError(f"Not one of our releases: {url}")
    try:
        with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 - https, checked above
            data = response.read(limit + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise UpdateError(f"Couldn't reach the download server ({exc}).") from None
    if len(data) > limit:
        raise UpdateError("The download is larger than it should be.")
    return data


def manifest(version: str = "") -> dict:
    """The signed manifest of ``version``, or of the latest release."""
    sys.path.insert(0, str(HERE / "appcode"))
    from services import release_manifest

    where = f"{RELEASES}/download/v{version}" if version else f"{RELEASES}/latest/download"
    data = _fetch(f"{where}/release.json", 1 << 20)
    signature = _fetch(f"{where}/release.json.sig", 4096).decode("ascii", "replace")
    try:
        release = release_manifest.verify(data, signature)
    except (release_manifest.Untrusted, ValueError) as exc:
        raise UpdateError(f"That release can't be trusted: {exc}.") from None
    if version and release["version"] != version:
        raise UpdateError(f"Asked for {version}, but that is {release['version']}.")
    return release


def available(current: str) -> dict | None:
    """The latest release's manifest when it is newer than ``current``."""
    release = manifest()
    from services import release_manifest

    if not release_manifest.newer(release["version"], current):
        return None
    if release["updater"] > UPDATER:
        raise UpdateError(f"IguanaXterm {release['version']} is out, but can't be installed from here. "
                          f"Download its installer and run it over this one:\n\n{RELEASES}/latest")
    return release


def setup_name(version: str) -> str:
    return f"IguanaXterm-{version}-setup.exe"


def download(release: dict, folder: Path, name: str) -> Path:
    """One of this release's files, whole and as signed. Reused if already here."""
    entry = release["files"].get(name)
    if entry is None:
        raise UpdateError(f"IguanaXterm {release['version']} has no {name}.")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name

    def intact(path: Path) -> bool:
        if not path.is_file() or path.stat().st_size != entry["size"]:
            return False
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest() == entry["sha256"]

    if intact(target):
        return target
    part = target.with_suffix(".part")
    url = f"{RELEASES}/download/v{release['version']}/{name}"
    try:
        with urllib.request.urlopen(url, timeout=60) as response, open(part, "wb") as out:  # noqa: S310
            left = entry["size"]
            while chunk := response.read(min(1 << 20, left + 1)):
                left -= len(chunk)
                if left < 0:
                    break
                out.write(chunk)
        if not intact(part):
            raise UpdateError("The download is damaged or isn't ours. Nothing was changed.")
        part.replace(target)
    except (OSError, http.client.HTTPException) as exc:
        raise UpdateError(f"The download failed ({exc}). Nothing was changed.") from None
    finally:
        part.unlink(missing_ok=True)
    return target


def _copy(source: Path, target: Path) -> None:
    """On disk when this returns, and never a half one under its own name."""
    part = target.with_name(target.name + ".part")
    try:
        with open(source, "rb") as given, open(part, "wb") as handle:
            os.chmod(part, 0o600)
            shutil.copyfileobj(given, handle)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copystat(source, part)   # last: the source may be read-only
        part.replace(target)
    except OSError:
        part.unlink(missing_ok=True)   # a full disk needs the room
        raise


def keep_current(data: Path) -> Path:
    """The data as it is, readable or not, before an old backup replaces it."""
    folder = data / "backups" / f"replaced-{time.strftime('%Y%m%d-%H%M%S')}"
    folder.mkdir(parents=True, mode=0o700)
    try:
        for name in (*DATA_FILES, "iguanaxterm.db-wal"):
            if (data / name).is_file():
                _copy(data / name, folder / name)
    except OSError:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder


def back_up(data: Path, version: str) -> Path:
    """The database, whole even while in use, and the keys. Keeps the last few."""
    root = data / "backups"
    folder = root / f"{version}-{time.strftime('%Y%m%d-%H%M%S')}"
    try:
        folder.mkdir(parents=True, mode=0o700)
        with closing(sqlite3.connect(data / "iguanaxterm.db")) as live, \
                closing(sqlite3.connect(folder / "iguanaxterm.db")) as copy:
            live.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")
            if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise UpdateError("The database is damaged, so it wasn't updated.")
        for name in DATA_FILES[1:]:
            if (data / name).is_file():
                _copy(data / name, folder / name)
    except UpdateError:
        shutil.rmtree(folder, ignore_errors=True)   # or it would push out a good one
        raise
    except (OSError, sqlite3.Error) as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise UpdateError(f"The backup failed ({exc}). Nothing was changed.") from None
    ours = sorted((p for p in root.iterdir() if re.fullmatch(r"\d+\.\d+\.\d+-\d{8}-\d{6}", p.name)),
                  key=lambda p: p.name.split("-", 1)[1])
    for old in ours[:-KEEP]:
        shutil.rmtree(old, ignore_errors=True)
    return folder


def prepare(release: dict, current: str, data: Path) -> dict:
    """Everything the helper needs, downloaded and checked while still running."""
    updates = data / "updates"
    new = download(release, updates, setup_name(release["version"]))
    # The way back, fetched first: afterwards may be too late.
    old = download(manifest(current), updates, setup_name(current))
    for stale in updates.glob("*-setup.exe"):
        if stale not in (new, old):
            stale.unlink(missing_ok=True)
    return {"new": str(new), "old": str(old), "new_version": release["version"], "old_version": current,
            "app": str(HERE.parent), "data": str(data)}


def claim():
    """
    Only one process at a time starts a helper. Windows drops the claim when the
    process ends; by then the helper is on record. Returns what gives it up.
    """
    if sys.platform != "win32":
        return lambda: None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateMutexW(None, False, "Local\\IguanaXterm-update")
    error = ctypes.get_last_error()
    if handle and error == 183:   # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
    if error in (183, 5):   # 5: held by a process with more rights
        raise UpdateError(BUSY)
    if not handle:
        raise UpdateError(f"The update couldn't start (Windows error {error}). Nothing was changed.")
    return lambda: kernel32.CloseHandle(handle)


def hand_over(plan: dict, wait_for: list[int]) -> None:
    """Start the helper. IguanaXterm must now quit; it waits for ``wait_for``."""
    give_up = claim()
    try:
        start_helper(plan, wait_for)
    except BaseException:
        give_up()
        raise


def start_helper(plan: dict, wait_for: list[int]) -> None:
    data = Path(plan["data"])
    try:
        busy = helper_running(json.loads(pending_file(data).read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError):
        busy = False
    if busy:
        raise UpdateError(BUSY)
    for old in (data / "updates").glob("helper*"):
        shutil.rmtree(old, ignore_errors=True)
    # A folder of its own: an earlier helper may still be showing its message.
    helper = data / "updates" / f"helper-{time.time_ns()}"
    # Python itself, without the packages: they are most of its size.
    shutil.copytree(Path(sys.executable).parent, helper,
                    ignore=lambda folder, names: ["Lib"] if Path(folder) == Path(sys.executable).parent else [])
    shutil.copy2(__file__, helper / "updater.py")
    (helper / "plan.json").write_text(json.dumps({**plan, "wait_for": wait_for}), encoding="utf-8")
    with open(data / "logs" / "update.log", "w", encoding="utf-8") as log:
        started = subprocess.Popen(
            [str(helper / "python.exe"), str(helper / "updater.py"), str(helper / "plan.json")],
            cwd=str(helper), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"},
            creationflags=NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    # Before it gets to it itself, so that no second one starts meanwhile.
    attempt(lambda: note(plan, pid=started.pid))


# ── after: the helper ─────────────────────────────────────────────────────────


def wait_gone(pid: int, seconds: float) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return True
    ended = kernel32.WaitForSingleObject(handle, int(seconds * 1000)) == 0
    kernel32.CloseHandle(handle)
    return ended


class Install:
    """The installed copy, as the helper drives it. Tests replace it."""

    def __init__(self, app: Path, data: Path) -> None:
        self.app, self.data = app, data
        self.launcher = app / "app" / "iguanaxterm_launcher.py"
        self.started: subprocess.Popen | None = None

    def _launcher(self, *args: str, exe: str = "python.exe") -> subprocess.Popen:
        return subprocess.Popen(
            [str(self.app / "python" / exe), str(self.launcher), *args], cwd=str(self.app / "app"),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)

    def setup(self, installer: str) -> bool:
        log = self.data / "logs" / "setup.log"
        process = subprocess.Popen(
            [installer, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER",
             f"/DIR={self.app}", f"/LOG={log}"])
        try:
            code = process.wait(timeout=SETUP_TIMEOUT)
        except subprocess.TimeoutExpired:
            # Setup works in a child of its own: end both before another one runs.
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           capture_output=True, creationflags=NO_WINDOW)
            code = f"nothing in {SETUP_TIMEOUT} s, ended: {process.wait(timeout=30)}"
        print(f"{Path(installer).name} exited {code}")
        return code == 0

    def stop(self) -> None:
        """As well as it can: a half-done install may have no Python to ask with."""
        try:
            self._launcher("--stop").wait(timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"stopping: {exc}")

    def start(self) -> None:
        self.started = self._launcher("--after-update", exe="pythonw.exe")

    def version(self) -> str:
        return version_in(self.app / "app")

    def answers(self, version: str) -> bool:
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            gone = self.started is not None and self.started.poll() is not None
            if self._launcher("--status").wait(timeout=60) == 0:
                return self.version() == version
            if gone:   # it gave up: no need to wait out the rest
                return False
            time.sleep(1)
        return False


def restore(backup: Path, data: Path) -> None:
    """Put a backup's database and keys back, the database last and at once."""
    if not (backup / "iguanaxterm.db").stat().st_size:
        raise OSError(f"{backup / 'iguanaxterm.db'} is empty")
    fresh = data / "iguanaxterm.db.restoring"
    _copy(backup / "iguanaxterm.db", fresh)   # first: the one that may not fit
    for name in DATA_FILES[1:]:
        # Updates don't change the keys, so mostly there is nothing to do; and
        # an empty one, from a power cut, must never replace a good one.
        if not (backup / name).is_file():
            continue
        key = (backup / name).read_bytes()
        have = (data / name).read_bytes() if (data / name).is_file() else b""
        if not key and not have:
            raise OSError(f"{backup / name} is empty, and so is the one in use")
        if key and key != have:
            _copy(backup / name, data / name)
    for attempt in range(20):
        try:
            for suffix in ("-wal", "-shm"):   # they belong to the one being replaced
                (data / f"iguanaxterm.db{suffix}").unlink(missing_ok=True)
            fresh.replace(data / "iguanaxterm.db")
            return
        except PermissionError:   # Windows: a process that was just ended still has it open
            if attempt == 19:
                raise
            time.sleep(0.5)


def version_in(folder: Path) -> str:
    """Which version is there; "" when that can't be read, as after a power cut."""
    try:
        text = (folder / "appcode" / "services" / "about.py").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""
    found = re.search(r'^VERSION = "(.+)"', text, re.M)
    return found.group(1) if found else ""


def helper_running(plan: dict) -> bool:
    """Whether the process on record is still our helper (Windows): numbers are reused."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    handle = kernel32.OpenProcess(0x1000, False, plan["pid"])  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    name, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
    found = kernel32.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size))
    kernel32.CloseHandle(handle)
    return bool(found) and "\\updates\\helper-" in name.value.lower() and not wait_gone(plan["pid"], 0)


def pending_file(data: Path) -> Path:
    return data / "updates" / "pending.json"


def note(plan: dict, pid: int | None = None) -> None:
    """
    Put on record that this process is updating, and where the way back is. If
    it is cut off (a restart, say), the next start finds this and can still go
    back; until then the app sees that it must wait.
    """
    file = pending_file(Path(plan["data"]))
    file.parent.mkdir(exist_ok=True)
    part = file.with_suffix(".part")
    part.write_text(json.dumps({**plan, "pid": os.getpid() if pid is None else pid}), encoding="utf-8")
    part.replace(file)


def attempt(step) -> bool:
    try:
        return step()
    except Exception as exc:  # noqa: BLE001 - whatever it is, go back
        print(f"{type(exc).__name__}: {exc}")
        return False


def finish(plan: dict, install: Install) -> tuple[bool, str]:
    """Install, check, and go back if needed. ``(updated, what to say)``."""
    new, data = plan["new_version"], Path(plan["data"])
    try:
        # Only now is nothing writing: work done since the question is in it.
        plan["backup"] = str(back_up(data, plan["old_version"]))
        note(plan)
    except (UpdateError, OSError) as exc:
        install.start()
        return False, f"IguanaXterm wasn't updated. {exc}"

    def update() -> bool:
        if not install.setup(plan["new"]):
            return False
        plan["opened"] = True   # from here on it may have changed the data
        note(plan)
        install.start()
        return install.answers(new)

    if attempt(update):
        return True, f"IguanaXterm is now version {new}."
    return False, go_back(plan, install)


def undo(plan: dict, install: Install) -> str:
    """
    For an update that was cut off, perhaps long ago: people may have worked
    since, so what the backup replaces is kept.
    """
    plan["opened"] = True   # by a start since then, if not by the helper
    try:
        if not Path(plan.get("kept") or "/nowhere").is_dir():   # or an earlier try made it
            plan["kept"] = str(keep_current(Path(plan["data"])))
            note(plan)
    except OSError as exc:
        return f"Your data couldn't be copied first ({exc}), so nothing was changed."
    return f"{go_back(plan, install)}\n\nThe data that was replaced:\n{plan['kept']}"


def is_over(updated: bool, installed: str, plan: dict) -> bool:
    """Whether the record of the update, and its way back, may go."""
    return updated or (installed == plan["old_version"] and plan.get("restored", True))


def go_back(plan: dict, install: Install) -> str:
    """The old version and its data again; returns what to say."""
    new, old = plan["new_version"], plan["old_version"]
    data, backup = Path(plan["data"]), Path(plan["backup"])
    print("going back")
    install.stop()
    # The data first: whatever happens to the program, the old one must never
    # open a database the new one changed.
    # When the new one never ran, the data is untouched and stays.
    plan["restored"] = not plan.get("opened") or attempt(lambda: restore(backup, data) or True)

    repair = plan.get("repair") or f"run this installer:\n{plan['old']}"
    if not plan["restored"]:
        # Then the old version may not run either. The record stays, so the next
        # start offers this again.
        return (f"IguanaXterm {new} didn't start, and your data couldn't be put back, so {old} wasn't either. "
                "Make sure the disk isn't full, then start IguanaXterm to try again.\n\n"
                f"By hand: delete iguanaxterm.db-wal and iguanaxterm.db-shm in {data}, copy the files from this "
                f"folder there, except empty ones:\n{backup}\n\nThen {repair}")

    def reinstall() -> bool:
        if not install.setup(plan["old"]):
            return False
        install.start()
        return install.answers(old)

    if attempt(reinstall):
        return (f"IguanaXterm {new} didn't start on this computer, so version {old} is back, "
                f"with your data as it was.\n\nThe log: {data / 'logs' / 'update.log'}")
    return (f"IguanaXterm {new} didn't start, and going back to {old} failed too.\n\n"
            f"Your data is as it was. There is a copy in:\n{backup}\n\nTo repair IguanaXterm, {repair}")


def main() -> int:
    plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    try:
        note(plan)
    except OSError as exc:   # IguanaXterm has quit by now: go on, or it stays away
        print(f"no record: {exc}")
    install = Install(Path(plan["app"]), Path(plan["data"]))
    if all([wait_gone(pid, 60) for pid in plan["wait_for"]]):
        updated, text = (False, undo(plan, install)) if plan.get("undo") else finish(plan, install)
    else:
        updated, text = False, ("IguanaXterm is still running, perhaps with a message waiting for an OK, "
                                "so nothing was changed. Quit it and try again.")
    print(text)
    result = Path(plan["data"]) / "updates" / "result.json"
    attempt(lambda: result.write_text(json.dumps({"updated": updated, "message": text}), encoding="utf-8"))
    if is_over(updated, install.version(), plan):
        pending_file(Path(plan["data"])).unlink(missing_ok=True)
    else:
        # Done, though the message below keeps this process: a start may try again.
        attempt(lambda: note(plan, pid=0))
    if not os.environ.get("GANXTERM_LAUNCHER_QUIET"):
        import ctypes

        flags = 0x10000 | 0x40000 | (0x40 if updated else 0x30)   # as launcher.message
        ctypes.windll.user32.MessageBoxW(None, text, "IguanaXterm", flags)
    return 0 if updated else 1


if __name__ == "__main__":
    sys.exit(main())
