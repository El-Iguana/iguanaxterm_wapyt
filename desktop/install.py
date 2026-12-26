#!/usr/bin/env python3
"""
Install the desktop app for this user, independent of the checkout.

Run it through ``desktop/install.sh``. The result (``~/.local/lib/iguanaxterm``)
has the repository's shape, so ``main.js`` finds ``service.py`` one folder up
in both::

    service.py  manage.py  appcode/     the app, with the browser's wapyt wheel
    .venv/                              Python and the packages from uv.lock
    desktop/                            main.js, the icon, Electron

It is built beside the target and swapped in, so a failed install leaves the
working one alone. Data (``~/.local/share/iguanaxterm``) is never touched,
except by ``--import`` into an install that has none.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HOME = Path.home()
XDG_DATA = Path(os.environ.get("XDG_DATA_HOME") or HOME / ".local" / "share")
PREFIX = HOME / ".local" / "lib" / "iguanaxterm"
MARKER = ".iguanaxterm-install"
WAPYT_REPO = "https://github.com/WAwesome-AI/wa_pytincture_widgetset.git"
# A server install's data volume: compose's name, then scripts/podman-run.sh's.
SERVER_VOLUMES = ("iguanaxterm-data", "ganxterm_data")


def _windows_build():
    """tools/windows/build.py: the same locked packages and browser wheel."""
    spec = importlib.util.spec_from_file_location("ix_build", ROOT / "tools" / "windows" / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Not in a release's package, which has all of this built already.
build = _windows_build() if (ROOT / "tools").is_dir() else None


def run(cmd: list, **kwargs) -> subprocess.CompletedProcess:
    print("  $ " + " ".join(str(part) for part in cmd), flush=True)
    return subprocess.run([str(part) for part in cmd], check=True, **kwargs)


def data_dir() -> Path:
    """As main.js and the Windows launcher."""
    return Path(os.environ.get("GANXTERM_DATA_DIR") or XDG_DATA / "iguanaxterm")


def entry_path() -> Path:
    return XDG_DATA / "applications" / "iguanaxterm.desktop"


def icon_path() -> Path:
    return XDG_DATA / "icons" / "hicolor" / "256x256" / "apps" / "iguanaxterm.png"


def desktop_entry(prefix: Path) -> str:
    electron = prefix / "desktop" / "node_modules" / "electron" / "dist" / "electron"
    return f"""[Desktop Entry]
Type=Application
Name=IguanaXterm
GenericName=Terminal Manager
Comment=SSH, Telnet, RDP and file transfers in one window
Exec="{electron}" "{prefix / 'desktop'}"
Icon=iguanaxterm
Terminal=false
Categories=System;TerminalEmulator;Network;RemoteAccess;
Keywords=ssh;sftp;ftp;telnet;rdp;terminal;
StartupWMClass=iguanaxterm
"""


def running_from(prefix: Path) -> bool:
    """Is that install's Electron running? (Its files are about to be replaced.)"""
    for link in Path("/proc").glob("[0-9]*/exe"):
        try:
            if Path(os.readlink(link).removesuffix(" (deleted)")).is_relative_to(prefix):
                return True
        except OSError:
            pass
    return False


def check_target(prefix: Path) -> None:
    """Only ever replace or remove a folder this script made."""
    if prefix.exists() and not (prefix / MARKER).is_file():
        sys.exit(f"{prefix} exists and is not an IguanaXterm install; move it away first")
    if running_from(prefix):
        sys.exit("IguanaXterm is running: quit it first")


def fetch_wapyt(work: Path, override: Path | None) -> Path:
    """The commit the Containerfile pins, as the image gets it."""
    if override:
        return override.resolve()
    ref = build.pinned_wapyt_ref()
    print("==> wapyt", ref[:12])
    target = work / "wapyt"
    run(["git", "clone", "--quiet", "--filter=blob:none", WAPYT_REPO, target])
    run(["git", "-C", target, "checkout", "--quiet", ref])
    return target


def install_python(stage: Path, wapyt: Path, work: Path) -> None:
    print("==> Python packages from uv.lock")
    # uv's own Python, not the system's or brew's, whose upgrades would break
    # this venv. Relocatable: the folder is renamed into place afterwards.
    run(["uv", "venv", "--quiet", "--managed-python", "--python", "3.13", "--relocatable", stage / ".venv"])
    install_packages(stage / ".venv" / "bin" / "python", wapyt, work)


def install_packages(python: Path, wapyt: Path, work: Path) -> None:
    pip = ["uv", "pip", "install", "--quiet", "--python", python]
    run([*pip, "-r", build.locked_requirements(work)])
    run([*pip, "--no-deps", "-r", work / "pytincture.txt"])
    wheels = work / "server-wheels"
    run(["uv", "build", "--wheel", "--quiet", "--out-dir", wheels, wapyt])
    run([*pip, "--no-deps", *sorted(wheels.glob("wapyt-*.whl"))])


def install_app(stage: Path, wheel: Path) -> None:
    print("==> the app")
    for name in ("service.py", "manage.py", "LICENSE"):
        shutil.copy2(ROOT / name, stage / name)
    shutil.copy2(ROOT / "tools" / "updater.py", stage / "updater.py")
    shutil.copytree(ROOT / "appcode", stage / "appcode", ignore=shutil.ignore_patterns(
        "__pycache__", "*.pyc", "wapyt-*.whl"))
    shutil.copy2(wheel, stage / "appcode" / wheel.name)


def install_electron(stage: Path) -> None:
    print("==> Electron")
    desktop = stage / "desktop"
    desktop.mkdir()
    for name in ("main.js", "update.py", "icon.png", "package.json", "package-lock.json"):
        shutil.copy2(HERE / name, desktop / name)
    run(["npm", "ci", "--no-audit", "--no-fund", "--silent"], cwd=desktop)
    # Newer npm skips dependency install scripts unless allowed; Electron's
    # downloads the binary, so run it if the binary is missing.
    if not (desktop / "node_modules" / "electron" / "dist" / "electron").exists():
        run(["node", "node_modules/electron/install.js"], cwd=desktop)


def swap_in(stage: Path, prefix: Path) -> None:
    old = prefix.with_name(prefix.name + ".old")
    shutil.rmtree(old, ignore_errors=True)
    if prefix.exists():
        prefix.rename(old)
    try:
        stage.rename(prefix)
    except OSError:
        if old.exists():
            old.rename(prefix)
        raise
    shutil.rmtree(old, ignore_errors=True)


def add_to_menu(prefix: Path) -> None:
    icon_path().parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(HERE / "icon.png", icon_path())
    entry_path().parent.mkdir(parents=True, exist_ok=True)
    entry_path().write_text(desktop_entry(prefix), encoding="utf-8")
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", entry_path().parent],
                       stderr=subprocess.DEVNULL, check=False)


def pull_guacd() -> None:
    if not shutil.which("podman"):
        print("note: podman not found, so RDP sites will be off (everything else works)")
        return
    text = (HERE / "main.js").read_text(encoding="utf-8")
    image = text.split('GUACD_IMAGE = "', 1)[1].split('"', 1)[0]
    print("==> guacd, for RDP")
    if subprocess.run(["podman", "image", "exists", image], check=False).returncode:
        try:
            run(["podman", "pull", "--quiet", image])
        except subprocess.CalledProcessError:
            print("note: guacd could not be downloaded; the app tries again when it starts")


# ── a server's data ─────────────────────────────────────────────────────────

def podman_lines(*args: str) -> list[str]:
    if not shutil.which("podman"):
        return []
    result = subprocess.run(["podman", *args], capture_output=True, text=True, check=False)
    return result.stdout.split() if result.returncode == 0 else []


def server_volume() -> str | None:
    names = podman_lines("volume", "ls", "--format", "{{.Name}}")
    return next((name for name in SERVER_VOLUMES if name in names), None)


def import_source(prefix: Path, source: str) -> None:
    with tempfile.TemporaryDirectory() as scratch:  # 0700: it holds the key
        path = Path(source).expanduser()
        if not path.exists():
            if source not in podman_lines("volume", "ls", "--format", "{{.Name}}"):
                sys.exit(f"--import: {source!r} is neither a file or folder nor a podman volume")
            users = podman_lines("ps", "--filter", f"volume={source}", "--format", "{{.Names}}")
            if users:
                sys.exit(f"--import: stop {', '.join(users)} first, so its data is complete")
            path = Path(scratch) / "volume.tar"
            run(["podman", "volume", "export", source, "--output", path])
        env = {**os.environ, "GANXTERM_DATA_DIR": str(data_dir())}
        if subprocess.run([prefix / ".venv" / "bin" / "python", prefix / "manage.py",
                           "import-data", path.resolve()], env=env, check=False).returncode:
            sys.exit("The app is installed, but the data was not imported (see above).")


def offer_import() -> str | None:
    """On a first install, the data of a server install found here."""
    if (data_dir() / "iguanaxterm.db").exists() or not sys.stdin.isatty():
        return None
    volume = server_volume()
    if volume is None:
        return None
    answer = input(f"Copy accounts and sites from the server install ({volume})? [y/N] ")
    return volume if answer.strip().lower() in ("y", "yes") else None


def uninstall(prefix: Path) -> int:
    check_target(prefix)
    shutil.rmtree(prefix, ignore_errors=True)
    # Only a menu entry that starts this install, not another one's.
    if entry_path().is_file() and str(prefix) in entry_path().read_text(encoding="utf-8"):
        entry_path().unlink()
        icon_path().unlink(missing_ok=True)
    print(f"Removed {prefix}. Your data is still in {data_dir()}.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="install.sh", description="Local install of IguanaXterm.")
    parser.add_argument("--import", dest="source", metavar="VOLUME|PATH",
                        help="copy a server's data into this install, if it has none")
    parser.add_argument("--uninstall", action="store_true", help="remove the app; data is kept")
    parser.add_argument("--prefix", type=Path, default=PREFIX, help=f"default: {PREFIX}")
    parser.add_argument("--no-menu", action="store_true", help="no application menu entry")
    parser.add_argument("--wapyt", type=Path, help="a wapyt checkout, instead of the pinned commit")
    args = parser.parse_args()
    prefix = args.prefix.expanduser().resolve()
    if args.uninstall:
        return uninstall(prefix)

    check_target(prefix)
    if args.source and (data_dir() / "iguanaxterm.db").exists():
        sys.exit(f"--import: {data_dir()} already has a database")
    source = args.source or offer_import()
    prefix.parent.mkdir(parents=True, exist_ok=True)
    # Beside the target, so the final rename stays on one file system.
    stage = Path(tempfile.mkdtemp(prefix=f".{prefix.name}-", dir=prefix.parent))
    try:
        with tempfile.TemporaryDirectory() as scratch:
            work = Path(scratch)
            wapyt = fetch_wapyt(work, args.wapyt)
            install_python(stage, wapyt, work)
            install_app(stage, build.browser_wheel(wapyt, work))
            install_electron(stage)
        (stage / MARKER).write_text(build.app_version() + "\n", encoding="utf-8")
        stage.chmod(0o755)
        check_target(prefix)
        swap_in(stage, prefix)
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    if not args.no_menu:
        add_to_menu(prefix)
    pull_guacd()
    if source:
        import_source(prefix, source)
    print(f"Installed IguanaXterm {build.app_version()} in {prefix}"
          + ("." if args.no_menu else "; it is in the application menu."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
