"""
scripts/update.sh, end to end, with real containers (#101).

    uv run python tests/update/update_smoke.py podman     # or docker

Builds the app's image, makes "releases" of it in a local registry, signs them
with a throwaway key and updates a compose project between them. Everything is
named ix-update-test, on its own ports and volumes: a real install on the same
machine is never touched. Needs `cryptography`: run it with
`uv run python`.
"""
from __future__ import annotations

import base64
import functools
import http.server
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
ENGINE = sys.argv[1] if len(sys.argv) > 1 else "podman"
NAME = "ix-update-test"
BASE = f"localhost/{NAME}:base"
results: list[bool] = []

private = Ed25519PrivateKey.generate()
PUBLIC = base64.b64encode(private.public_key().public_bytes(
    serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()


START = time.monotonic()


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append(ok)
    print(f"{time.monotonic() - START:4.0f}s " + ("PASS " if ok else "FAIL ") + name + (f"\n{detail}" if detail and not ok else ""), flush=True)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        pass


def engine(*args: str, check: bool = True, **kwargs) -> str:
    done = subprocess.run([ENGINE, *args], text=True, capture_output=True, **kwargs)
    if check and done.returncode:
        raise RuntimeError(f"{ENGINE} {' '.join(args)}: {done.stderr}")
    return done.stdout.strip()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# A version that changes the database, as a migration does, then never answers.
BROKEN = ('CMD ["python", "-c", "import signal,sqlite3,time; signal.signal(15, lambda *_: exit()); d=sqlite3.connect(\'/data/iguanaxterm.db\'); '
          "d.execute('DROP TABLE users'); d.commit(); print('broken on purpose', flush=True); time.sleep(600)\"]")


def main() -> int:
    registry_port, app_port = free_port(), free_port()
    registry = f"localhost:{registry_port}"
    pull_options = "--tls-verify=false" if ENGINE == "podman" else ""
    with tempfile.TemporaryDirectory(prefix="ix-update-") as scratch:
        work = Path(scratch)
        site, project, backups = work / "site", work / "project", work / "backups"
        for folder in (site, project):
            folder.mkdir()

        handler = functools.partial(Quiet, directory=str(site))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        releases = f"http://127.0.0.1:{server.server_port}"

        def compose(*args: str, check: bool = True) -> str:
            return engine("compose", "-p", NAME, *args, cwd=project, check=check)

        def cleanup() -> None:
            if (project / "compose.yaml").exists():
                compose("down", "-v", "-t", "1", check=False)
            engine("rm", "-f", "-v", f"{NAME}-registry", check=False)
            for image in engine("images", "--format", "{{.Repository}}:{{.Tag}}").splitlines():
                if (NAME in image or image.split("/")[-1].startswith(f"iguanaxterm-backup:{NAME}-")) and image != BASE:
                    engine("rmi", "-f", image, check=False)

        def make_release(version: str, extra: str = "", key=private, guacd: str = "", days_old: int = 9) -> str:
            """Build, push and sign one release; returns its image digest."""
            tag = f"{registry}/{NAME}:{version}"
            engine("build", "-q", "-t", tag, "-", input=(
                f"FROM {BASE}\nRUN sed -i 's/^VERSION = .*/VERSION = \"{version}\"/' appcode/services/about.py\n{extra}\n"))
            digest = push(tag)
            manifest = json.dumps({
                "version": version, "published": int(time.time()) - days_old * 86400, "updater": 1,
                "image": f"{registry}/{NAME}@{digest}", "guacd": guacd or GUACD, "files": {}}).encode()
            publish(version, manifest, base64.b64encode(key.sign(manifest)).decode())
            return digest

        def push(tag: str) -> str:
            digest_file = work / "digest"
            if ENGINE == "podman":
                engine("push", "-q", "--tls-verify=false", "--digestfile", str(digest_file), tag)
                return digest_file.read_text().strip()
            return re.search(r"sha256:[0-9a-f]{64}", engine("push", tag)).group(0)

        def publish(version: str, manifest: bytes, signature: str) -> None:
            for folder in (site / "latest/download", site / f"download/v{version}"):
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "release.json").write_bytes(manifest)
                (folder / "release.json.sig").write_text(signature)

        def update(*args: str, prefix: str = "") -> tuple[int, str]:
            command = ["bash", str(ROOT / "scripts/update.sh"), "--name", NAME,   # which engine, it finds out
                       "--backups", str(backups), "--releases", releases, "--key", PUBLIC, "--timeout", "40", *args]
            if prefix:
                command = ["bash", "-c", prefix + ' exec "$@"', "x", *command]
            done = subprocess.run(command, text=True, capture_output=True, stdin=subprocess.DEVNULL,
                                  env={**os.environ, "IX_PULL_OPTIONS": pull_options})
            return done.returncode, done.stdout + done.stderr

        def running() -> str:
            return engine("exec", NAME, "python", "-c", "import sys; sys.path.insert(0, 'appcode'); "
                          "from services.about import VERSION; print(VERSION)", check=False)

        def users() -> str:
            return engine("exec", NAME, "python", "manage.py", "users", check=False)

        def guacd() -> str:
            """The running guacd's digest: Podman leaves the tag out of the name."""
            return engine("inspect", "--format", "{{.Config.Image}}", f"{NAME}-guacd", check=False).split("@")[-1]

        def saved() -> list[str]:
            return sorted(p.name for p in backups.glob("*.tar")) if backups.exists() else []

        text = (ROOT / "compose.yaml").read_text()
        GUACD = re.search(r"docker\.io/guacamole/guacd:[\w.]+@sha256:\w+", text).group(0)
        for old, new in (("name: iguanaxterm-", f"name: {NAME}-"), ("container_name: iguanaxterm", f"container_name: {NAME}"),
                         ("name: iguanaxterm\n", f"name: {NAME}\n"), ("image: ghcr.io/el-iguana/iguanaxterm_wapyt:latest",
                                                                        f"image: localhost/{NAME}:latest")):
            assert old in text, old
            text = text.replace(old, new)
        assert not re.search(r"(container_name|name): iguanaxterm", text), "would touch a real install"

        cleanup()
        try:
            if not engine("images", "-q", BASE) or "--rebuild" in sys.argv:
                engine("build", "-q", "-t", BASE, "-f", "Containerfile", ".", cwd=ROOT)
            engine("run", "-d", "--name", f"{NAME}-registry", "-p", f"127.0.0.1:{registry_port}:5000",
                   "docker.io/library/registry:3")
            time.sleep(2)

            # An install of 9.0.0, started the ordinary way.
            make_release("9.0.0")
            engine("tag", f"{registry}/{NAME}:9.0.0", f"localhost/{NAME}:latest")
            (project / "compose.yaml").write_text(text)
            (project / ".env").write_text(f"GANXTERM_ADMIN_PASS=test-password\nGANXTERM_PORT={app_port}\n"
                                          "GANXTERM_UPDATE_CHECK=off\n")
            compose("up", "-d", "--no-build")
            for _ in range(60):
                if "admin" in users() and not subprocess.run(
                        [ENGINE, "exec", NAME, "python", "manage.py", "health"], capture_output=True).returncode:
                    break
                time.sleep(1)
            engine("exec", "-i", NAME, "python", "manage.py", "reset-password", "keeper", "--create",
                   "--password-stdin", input="keep-this-one\n")
            engine("exec", NAME, "python", "-c", "import sys; sys.path.insert(0, 'appcode'); "
                   "from services.db import encrypt; encrypt('x')")   # creates secret.key
            engine("exec", NAME, "sh", "-c", "mkdir -p /data/downloads && echo big > /data/downloads/file")

            code, out = update("--yes")
            check("nothing to do on the latest", code == 0 and "up to date" in out, out)

            make_release("9.0.1", days_old=1)
            code, out = update("--check")
            check("--check reports and changes nothing", code == 0 and "9.0.1 is out" in out and running() == "9.0.0", out)
            code, out = update("--yes", "--min-age", "3")
            check("--min-age leaves a young release alone", code == 0 and "Leaving it" in out and running() == "9.0.0", out)
            code, out = update()
            check("without a terminal it needs --yes", code != 0 and running() == "9.0.0", out)

            make_release("9.0.2", key=Ed25519PrivateKey.generate())
            code, out = update("--yes")
            check("a bad signature is refused", code != 0 and "can't be trusted" in out and running() == "9.0.0", out)

            manifest = json.dumps({"version": "9.0.3", "published": 1, "updater": 1, "guacd": GUACD, "files": {},
                                   "image": f"{registry}/{NAME}@sha256:{'0' * 64}"}).encode()
            publish("9.0.3", manifest, base64.b64encode(private.sign(manifest)).decode())
            code, out = update("--yes")
            check("a failed download changes nothing",
                  code != 0 and "download failed" in out and running() == "9.0.0" and not saved(), out)

            make_release("9.0.4")
            engine("exec", NAME, "sh", "-c", "head -c 80000000 /dev/zero > /data/filler")
            code, out = update("--yes", prefix="ulimit -f 40000;")   # room for 40 MB of the 80
            engine("exec", NAME, "rm", "-f", "/data/filler")
            check("a full disk: the old version runs on, no half backup",
                  code != 0 and "backup failed" in out and running() == "9.0.0" and not saved(), out)

            # As after "git pull" for a release with another guacd: the compose
            # file already names it, and nothing has downloaded it.
            engine("pull", "-q", GUACD)
            engine("build", "-q", "-t", f"{registry}/guacamole/guacd:x", "-", input=f"FROM {GUACD}\nLABEL ix=test\n")
            other = f"{registry}/guacamole/guacd@{push(f'{registry}/guacamole/guacd:x')}"
            engine("rmi", "-f", f"{registry}/guacamole/guacd:x")
            (project / "compose.yaml").write_text(text.replace(GUACD, other))

            make_release("9.0.5", BROKEN, guacd=other)
            before = users()
            code, out = update("--yes", "--timeout", "8")
            check("a version that never answers is rolled back", code != 0 and "running again" in out
                  and running() == "9.0.0", out)
            check("... with the accounts it had destroyed", users() == before and "keeper" in before, users())
            check("... and saved folders untouched",
                  engine("exec", NAME, "cat", "/data/downloads/file", check=False) == "big")

            check("... and the guacd that was running", guacd() == GUACD.split("@")[-1], guacd())
            code, out = update("--yes")
            check("a version that failed isn't tried again by itself",
                  code == 0 and "failed here before" in out and running() == "9.0.0", out)

            other_run = subprocess.Popen(["flock", str(project), "sleep", "60"])
            time.sleep(0.5)
            make_release("9.0.6", guacd=other)
            code, out = update("--yes")
            check("two updates don't run at once", code != 0 and "another update" in out and running() == "9.0.0", out)
            subprocess.run(["pkill", "-P", str(other_run.pid)])
            other_run.wait()

            code, out = update("--yes")
            check("an update goes through", code == 0 and running() == "9.0.6", out)
            check("... keeping accounts", users() == before, users())
            env = (project / ".env").read_text()
            check("... with the guacd it pins, from the compose file",
                  guacd() == other.split("@")[-1] and "GANXTERM_GUACD_IMAGE" not in env, f"{guacd()}\n{env}")
            check("... leaving the rest of .env",
                  "GANXTERM_ADMIN_PASS=test-password" in env, env)
            compose("up", "-d")
            check("a plain compose up afterwards keeps it", running() == "9.0.6")
            tar = backups / saved()[-1]
            listing = subprocess.run(["tar", "tf", tar], text=True, capture_output=True).stdout
            check("the backup is private, has the key, not the saved folders",
                  tar.stat().st_mode & 0o077 == 0 and "secret.key" in listing and "downloads" not in listing, listing)

            (project / ".env").chmod(0o400)
            make_release("9.0.7")
            code, out = update("--yes")
            check("a .env that must change but can't is found out first",
                  code != 0 and "can't write" in out and running() == "9.0.6", out)
            (project / ".env").chmod(0o600)
            mine = [f"{NAME}-9.0.0-2020010{day}-000000.tar" for day in (1, 2, 3)]
            for age, name in enumerate([*mine, "photos.tar", "other-9.0.0-20200101-000000.tar"], 1):
                shutil.copy(tar, backups / name)
                os.utime(backups / name, (age, age))
            code, out = update("--yes")
            left = [name for name in saved() if name.startswith(NAME)]
            check("only its own last three backups are kept",
                  code == 0 and len(left) == 3 and mine[0] not in left and len(saved()) == 5, f"{saved()}\n{out}")
            check("a guacd the compose file doesn't name goes into .env",
                  guacd() == GUACD.split("@")[-1] and f"GANXTERM_GUACD_IMAGE={GUACD}" in (project / ".env").read_text(), guacd())
            code, out = update("--yes", "--version", "9.0.4")
            check("an older version is refused", code != 0 and "older" in out and running() == "9.0.7", out)

            make_release("9.0.8")
            pinned = engine("image", "inspect", "--format", "{{index .RepoDigests 0}}", f"{registry}/{NAME}:9.0.7")
            (project / "compose.yaml").write_text(text.replace(f"image: localhost/{NAME}:latest", f"image: {pinned}"))
            code, out = update("--yes")
            check("an image pinned by digest is refused before anything stops",
                  code != 0 and "by digest" in out and running() == "9.0.7", out)
            (project / "compose.yaml").write_text(text)

            # Ctrl-C while the new version isn't answering, and again while the
            # old one is being put back: both go to the whole process group.
            # .env has nothing to change here, so it may be read-only.
            env_file = project / ".env"
            env_file.write_text("".join(line for line in env_file.read_text().splitlines(True) if "GUACD" not in line))
            env_file.chmod(0o400)
            make_release("9.0.9", BROKEN)
            # "up" takes a while longer here, so Ctrl-C always comes during it:
            # its output goes to a file, and "Going back" must not.
            slow = work / "slow"
            slow.write_text(f'#!/bin/sh\n{ENGINE} "$@" || exit\ncase " $* " in *" up "*) sleep 4 ;; esac\n')
            slow.chmod(0o700)
            command = ["bash", str(ROOT / "scripts/update.sh"), "--engine", str(slow), "--name", NAME, "--yes",
                       "--backups", str(backups), "--releases", releases, "--key", PUBLIC, "--timeout", "60"]
            with open(work / "errors", "w") as errors:
                run = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, stdin=subprocess.DEVNULL,
                                       text=True, start_new_session=True,
                                       env={**os.environ, "IX_PULL_OPTIONS": pull_options})

            output = []

            def said(words: str) -> bool:
                for line in run.stdout:
                    output.append(line)
                    if words in line:
                        return True
                return False

            started = said("Starting IguanaXterm 9.0.9")
            # Once it runs: before that there is nothing to go back from.
            for _ in range(120):
                if "broken on purpose" in engine("logs", NAME, check=False):
                    break
                time.sleep(0.5)
            os.killpg(run.pid, signal.SIGINT)
            back = said("Going back")
            run.stdout.close()   # as when the terminal is gone: messages now fail
            for _ in range(4):
                time.sleep(0.4)
                os.killpg(run.pid, signal.SIGINT)
            code = run.wait(120)
            check("Ctrl-C goes back, and pressing it again doesn't stop that",
                  started and back and code != 0 and running() == "9.0.7" and users() == before,
                  f"{started} {back} {code} {running()}\n{''.join(output)}{(work / 'errors').read_text()}")
            check("... and that version may be tried again, with nothing holding the lock",
                  not (backups / f"{NAME}.failed").exists()
                  and subprocess.run(["flock", "-n", str(project), "true"]).returncode == 0)
        finally:
            cleanup()
            server.shutdown()
    print("ALL PASS" if results and all(results) else "FAILED")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
