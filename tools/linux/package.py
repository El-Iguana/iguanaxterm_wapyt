#!/usr/bin/env python3
"""
Build the Linux desktop app's release files (#100), on x86_64 Linux:

    uv run --no-project --python 3.13 python tools/linux/package.py [--wapyt DIR]

``dist/IguanaXterm-<version>-linux-x86_64.tar.gz``
    What ``desktop/install.py`` installs, with a whole Python instead of a venv,
    so it needs no git, uv or npm. ``./install.sh`` in it installs it.
``dist/electron-<version>-linux-x64.tar.gz``
    Electron, apart: most of the size, and most updates don't change it.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL = '''#!/bin/sh
# Installs IguanaXterm for you, on this computer only (INSTALL.md, section 13).
here="$(cd "$(dirname "$0")" && pwd)" && exec "$here/.venv/bin/python" "$here/desktop/update.py" install "$@"
'''


def _installer():
    spec = importlib.util.spec_from_file_location("ix_install", ROOT / "desktop" / "install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pack(folder: Path, target: Path) -> Path:
    subprocess.run(["tar", "--owner=0", "--group=0", "-czf", target, "-C", folder.parent, folder.name], check=True)
    print(f"==> {target} ({target.stat().st_size / 2**20:.0f} MB)")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--wapyt", type=Path, help="a wapyt checkout, instead of the pinned commit")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    installer = _installer()
    version = installer.build.app_version()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        stage = work / f"IguanaXterm-{version}"
        stage.mkdir()
        wapyt = installer.fetch_wapyt(work, args.wapyt)

        print("==> Python")
        uv = ["uv", "python"]
        subprocess.run([*uv, "install", "--quiet", "3.13"], check=True)
        found = subprocess.run([*uv, "find", "--managed-python", "--no-project", "3.13"],
                               check=True, capture_output=True, text=True).stdout.strip()
        # Where .venv is elsewhere, so main.js finds it the same way. A whole
        # Python finds its own files wherever the folder is moved.
        shutil.copytree(Path(found).resolve().parent.parent, stage / ".venv", symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__", "test", "EXTERNALLY-MANAGED", "include"))
        installer.install_packages(stage / ".venv" / "bin" / "python", wapyt, work)

        installer.install_app(stage, installer.build.browser_wheel(wapyt, work))
        installer.install_electron(stage)
        shutil.copy2(ROOT / "desktop" / "install.py", stage / "desktop" / "install.py")
        (stage / "install.sh").write_text(INSTALL, encoding="utf-8")
        (stage / "install.sh").chmod(0o755)
        (stage / installer.MARKER).write_text(version + "\n", encoding="utf-8")

        electron = json.loads((stage / "desktop" / "package.json").read_text())["devDependencies"]["electron"]
        dist = work / f"electron-{electron}"
        (stage / "desktop" / "node_modules" / "electron" / "dist").rename(dist)
        shutil.rmtree(stage / "desktop" / "node_modules")
        pack(stage, args.out / f"IguanaXterm-{version}-linux-x86_64.tar.gz")
        pack(dist, args.out / f"electron-{electron}-linux-x64.tar.gz")
    return 0


if __name__ == "__main__":
    sys.exit(main())
