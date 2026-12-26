#!/usr/bin/env python3
"""
Updating the Linux desktop app (#100), and installing it from its package.

``main.js`` runs this, with the install's own Python; a web request never can.
Each command prints one line of JSON, with ``error`` when it couldn't.

    update.py check                  is there a newer release?
    update.py prepare                download and check it, unpacked beside the install
    update.py hand-over PID [ARGS]   start the helper; the app (PID) must now quit
    update.py go-back PID [ARGS]     the same, to undo an update that was cut off
    update.py settle                 that one works after all: tidy up
    update.py install [...]          (from an unpacked package) install it

The helper waits for the app to be gone, backs up the data, swaps the folders
and starts the new version. If that doesn't answer, the old folder and the
backup go back. The shared part is ``tools/updater.py``.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Going back runs from the old copy, since the new one may be what is broken.
PREFIX = Path(os.environ.get("IGUANAXTERM_PREFIX") or HERE.parent)
for _folder in (HERE, HERE.parent, HERE.parent / "tools"):   # the helper, an install, a checkout
    if (_folder / "updater.py").is_file():
        sys.path.insert(0, str(_folder))
        break
import updater  # noqa: E402
from updater import UpdateError  # noqa: E402

MARKER = ".iguanaxterm-install"
LEFT = ("previous", "next", "swap")   # what an update may leave beside the install
ELECTRON = Path("desktop") / "node_modules" / "electron" / "dist"


def data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(os.environ.get("GANXTERM_DATA_DIR") or Path(base) / "iguanaxterm")


def version(prefix: Path) -> str:
    return updater.version_in(prefix)


def beside(prefix: Path, what: str) -> Path:
    """On the same file system, so putting it in place is a rename."""
    return prefix.with_name(f".{prefix.name}.{what}")


def old_copy(prefix: Path, wanted: str) -> Path | None:
    """The version before a cut-off update, wherever that left it."""
    for what in LEFT:
        if version(beside(prefix, what)) == wanted and (beside(prefix, what) / MARKER).is_file():
            return beside(prefix, what)
    return None


def exchange(one: Path, other: Path) -> None:
    """Swap two folders in one step, so there is an install at every moment."""
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        if rename(-100, os.fsencode(one), -100, os.fsencode(other), 2) == 0:   # AT_FDCWD, RENAME_EXCHANGE
            return
    except AttributeError:   # an old C library
        pass
    between = beside(one, "swap")   # not on this file system
    one.rename(between)
    try:
        other.rename(one)
    except OSError:
        between.rename(one)
        raise
    between.rename(other)


# ── before: called by the app ────────────────────────────────────────────────


def unpack(archive: Path, target: Path) -> None:
    """The one folder in ``archive`` becomes ``target``."""
    work = target.with_name(target.name + ".unpacking")
    shutil.rmtree(work, ignore_errors=True)
    try:
        work.mkdir(parents=True)
        with tarfile.open(archive) as package:
            package.extractall(work, filter="data")
        inner, = work.iterdir()
        target.parent.mkdir(parents=True, exist_ok=True)
        inner.rename(target)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def add_electron(stage: Path, release: dict, downloads: Path) -> None:
    """Its own download, and only when the version changed: it is most of the size."""
    package = json.loads((stage / "desktop" / "package.json").read_text(encoding="utf-8"))
    wanted = package["devDependencies"]["electron"]
    have = PREFIX / ELECTRON
    if (have / "version").is_file() and (have / "version").read_text().strip() == wanted:
        (stage / ELECTRON).parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(have, stage / ELECTRON, symlinks=True)
        return
    unpack(updater.download(release, downloads, f"electron-{wanted}-linux-x64.tar.gz"), stage / ELECTRON)


def prepare() -> dict:
    release = updater.available(version(PREFIX))
    if release is None:
        raise UpdateError("There is nothing newer.")
    new, downloads, stage = release["version"], data_dir() / "updates", beside(PREFIX, "next")
    shutil.rmtree(stage, ignore_errors=True)
    try:
        unpack(updater.download(release, downloads, f"IguanaXterm-{new}-linux-x86_64.tar.gz"), stage)
        add_electron(stage, release, downloads)
        if version(stage) != new or not (stage / MARKER).is_file():
            raise UpdateError("That package isn't what it says it is. Nothing was changed.")
    except (OSError, tarfile.TarError, ValueError, KeyError) as exc:
        shutil.rmtree(stage, ignore_errors=True)
        raise UpdateError(f"The new version couldn't be unpacked ({exc}). Nothing was changed.") from None
    except UpdateError:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    finally:
        for archive in downloads.glob("*.tar.gz"):   # unpacked, or no use
            archive.unlink(missing_ok=True)
    return {"version": new}


def helper_python(folder: Path) -> Path:
    """A Python that isn't in the folder about to be moved; no packages needed."""
    base = Path(sys.base_prefix).resolve()
    if not any(base.is_relative_to(folder.resolve()) for folder in (PREFIX, HERE.parent)):
        return base / "bin" / "python3"   # install.sh: uv's own
    shutil.copytree(base, folder / "python", symlinks=True,
                    ignore=shutil.ignore_patterns("site-packages", "__pycache__", "include", "share"))
    return folder / "python" / "bin" / "python3"


def pending() -> dict:
    try:
        return json.loads(updater.pending_file(data_dir()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def settle() -> dict:
    updater.pending_file(data_dir()).unlink(missing_ok=True)
    for what in LEFT:
        shutil.rmtree(beside(PREFIX, what), ignore_errors=True)
    return {"settled": True}


def go_back(pid: int, args: list[str]) -> dict:
    plan = pending()
    if not plan.get("backup") or not old_copy(PREFIX, plan["old_version"]):
        raise UpdateError("There is nothing to go back to.")
    return hand_over(pid, args, {**plan, "undo": True})


def hand_over(pid: int, args: list[str], plan: dict | None = None) -> dict:
    data = data_dir()
    if plan is None:
        old = version(PREFIX)
        plan = {"new": "new", "old": "old", "new_version": version(beside(PREFIX, "next")), "old_version": old,
                "app": str(PREFIX), "data": str(data),
                "repair": f"download version {old} and run its install.sh:\n{updater.RELEASES}/tag/v{old}"}
    helper = data / "updates" / "helper"
    shutil.rmtree(helper, ignore_errors=True)
    helper.mkdir(parents=True, mode=0o700)
    python = helper_python(helper)
    for source in (Path(updater.__file__), Path(__file__)):
        shutil.copy2(source, helper / source.name)
    (data / "updates" / "result.json").unlink(missing_ok=True)
    (helper / "plan.json").write_text(json.dumps({**plan, "wait_for": pid, "args": args}), encoding="utf-8")
    command = [str(python), str(helper / "update.py"), "helper", str(helper / "plan.json")]
    # In a scope of its own where there is systemd: the desktop may end
    # whatever is left in the app's scope once the app is gone.
    scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
    try:
        if subprocess.run([*scope, "true"], capture_output=True, timeout=10).returncode == 0:
            command = [*scope, *command]
    except (OSError, subprocess.TimeoutExpired):
        pass
    (data / "logs").mkdir(exist_ok=True)
    with open(data / "logs" / "update.log", "w", encoding="utf-8") as log:
        process = subprocess.Popen(command, cwd="/", stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   env={**os.environ, "PYTHONUNBUFFERED": "1"}, start_new_session=True)
    # Only quit once it is there: from then on, another copy that is opened waits.
    for _ in range(100):
        if pending().get("pid") == process.pid:
            return {"started": True}
        if process.poll() is not None:
            break
        time.sleep(0.1)
    process.kill()
    raise UpdateError(f"The update couldn't start; {data / 'logs' / 'update.log'} says why. Nothing was changed.")


# ── after: the helper ────────────────────────────────────────────────────────


def wait_gone(pid: int, seconds: float) -> bool:
    try:
        handle = os.pidfd_open(pid)
    except ProcessLookupError:
        return True
    try:
        return bool(select.select([handle], [], [], seconds)[0])
    finally:
        os.close(handle)


class Install:
    """The installed copy, for ``updater.finish``."""

    def __init__(self, plan: dict) -> None:
        self.plan, self.prefix, self.args = plan, Path(plan["app"]), plan["args"]
        self.previous, self.next = beside(self.prefix, "previous"), beside(self.prefix, "next")
        self.ready = Path(plan["data"]) / "updates" / "ready.json"
        self.app: subprocess.Popen | None = None

    def setup(self, which: str) -> bool:
        if which == "new":
            shutil.rmtree(self.previous, ignore_errors=True)
            exchange(self.prefix, self.next)
            self.next.rename(self.previous)
        elif version(self.prefix) != self.plan["old_version"]:   # or it never moved
            old = old_copy(self.prefix, self.plan["old_version"])
            if old is None:
                return False
            if old != self.previous:   # out of the way of exchange()'s own "swap"
                shutil.rmtree(self.previous, ignore_errors=True)
                old.rename(self.previous)
                old = self.previous
            if self.prefix.exists():
                exchange(self.prefix, old)
            else:
                old.rename(self.prefix)
        return True

    def start(self) -> None:
        self.ready.unlink(missing_ok=True)
        self.app = subprocess.Popen(
            [str(self.prefix / ELECTRON / "electron"), str(self.prefix / "desktop"), *self.args],
            cwd=str(Path.home()), stdin=subprocess.DEVNULL, start_new_session=True,
            env={**os.environ, "IGUANAXTERM_READY": str(self.ready)})

    def stop(self) -> None:
        if self.app is None:
            return
        for sign, seconds in ((signal.SIGTERM, 30), (signal.SIGKILL, 10)):
            try:
                # Everything it started, though it may itself be gone already.
                os.killpg(self.app.pid, sign)
                self.app.wait(timeout=seconds)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass

    def answers(self, wanted: str) -> bool:
        deadline = time.monotonic() + updater.START_TIMEOUT
        while time.monotonic() < deadline:
            if self.ready.exists():
                return json.loads(self.ready.read_text(encoding="utf-8"))["version"] == wanted
            if self.app.poll() is not None:
                return False
            time.sleep(0.3)
        return False


def tell(text: str) -> None:
    """When no window of ours is left to say it."""
    for command in (["kdialog", "--error", text], ["zenity", "--error", "--no-markup", "--text", text],
                    ["notify-send", "--urgency=critical", "IguanaXterm", text]):
        if shutil.which(command[0]):
            subprocess.Popen(command, start_new_session=True)
            return


def flush(*folders: Path) -> bool:
    """Their file systems to the disk. A stuck one is left to itself."""
    return subprocess.Popen(["sync", "-f", *map(str, folders)], start_new_session=True).wait(timeout=30) == 0


def on_record(plan: dict) -> bool:
    """Whether the record is still this update's, and not a newer one's."""
    file = updater.pending_file(Path(plan["data"]))
    return file.is_file() and json.loads(file.read_text(encoding="utf-8")) == {**plan, "pid": 0}


def helper(plan: dict) -> int:
    install = Install(plan)
    result = Path(plan["data"]) / "updates" / "result.json"
    updater.note(plan)
    if wait_gone(plan["wait_for"], 60):
        updated, text = (False, updater.undo(plan, install)) if plan.get("undo") else updater.finish(plan, install)
    else:
        updated, text = False, "IguanaXterm didn't quit, so nothing was changed. Quit it and try again."
    print(text)
    part = result.with_suffix(".part")
    updater.attempt(lambda: part.write_text(json.dumps({"updated": updated, "message": text}), encoding="utf-8")
                    and part.replace(result))   # the app, started by us, shows it
    # After the result: the app takes no record and no result for a helper that
    # was ended. No process on it: what is left must not keep a start waiting.
    updater.attempt(lambda: updater.note(plan, pid=0))
    if install.app is None or install.app.poll() is not None:
        tell(text)
    if updater.is_over(updated, version(install.prefix), plan):
        shutil.rmtree(install.next, ignore_errors=True)
        # Then the way back can go. Otherwise the next start that works clears it.
        if updater.attempt(lambda: flush(install.prefix, Path(plan["data"])) and on_record(plan)):
            updater.pending_file(Path(plan["data"])).unlink(missing_ok=True)
            for what in LEFT:
                if what != "next":   # by now it could be another update's
                    shutil.rmtree(beside(install.prefix, what), ignore_errors=True)
    return 0 if updated else 1


# ── installing from the package ──────────────────────────────────────────────


def install_package(argv: list[str]) -> int:
    import install as installer   # desktop/install.py, beside this file

    parser = argparse.ArgumentParser(prog="install.sh", description="Install IguanaXterm for this user.")
    parser.add_argument("--import", dest="source", metavar="VOLUME|PATH",
                        help="copy a server's data into this install, if it has none")
    parser.add_argument("--prefix", type=Path, default=installer.PREFIX, help=f"default: {installer.PREFIX}")
    parser.add_argument("--no-menu", action="store_true", help="no application menu entry")
    args = parser.parse_args(argv)
    prefix = args.prefix.expanduser().resolve()
    installer.check_target(prefix)
    if args.source and (data_dir() / "iguanaxterm.db").exists():
        sys.exit(f"--import: {data_dir()} already has a database")
    source = args.source or installer.offer_import()
    stage = beside(prefix, "next")
    data_dir().mkdir(mode=0o700, parents=True, exist_ok=True)   # before anything makes it with other rights
    prefix.parent.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(stage, ignore_errors=True)
    try:
        print("==> copying", flush=True)
        shutil.copytree(PREFIX, stage, symlinks=True)
        print("==> Electron", flush=True)
        add_electron(stage, updater.manifest(version(PREFIX)), data_dir() / "updates")
        installer.check_target(prefix)   # again: it may have been opened meanwhile
        installer.swap_in(stage, prefix)
    except UpdateError as exc:
        sys.exit(str(exc))
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        for archive in (data_dir() / "updates").glob("*.tar.gz"):
            archive.unlink()
    if not args.no_menu:
        installer.add_to_menu(prefix)
    installer.pull_guacd()
    if source:
        installer.import_source(prefix, source)
    print(f"Installed IguanaXterm {version(prefix)} in {prefix}"
          + ("." if args.no_menu else "; it is in the application menu."))
    return 0


def main(argv: list[str]) -> int:
    command, *rest = argv or [""]
    if command == "helper":
        return helper(json.loads(Path(rest[0]).read_text(encoding="utf-8")))
    if command == "install":
        return install_package(rest)
    try:
        if command == "check":
            release = updater.available(version(PREFIX))
            answer = {"version": release and release["version"], "current": version(PREFIX)}
        elif command == "prepare":
            answer = prepare()
        elif command == "hand-over":
            answer = hand_over(int(rest[0]), rest[1:])
        elif command == "go-back":
            answer = go_back(int(rest[0]), rest[1:])
        elif command == "settle":
            answer = settle()
        else:
            sys.exit(__doc__)
    except (UpdateError, OSError) as exc:
        answer = {"error": str(exc)}
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
