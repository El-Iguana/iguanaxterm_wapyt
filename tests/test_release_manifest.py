"""Release signing (#100-#102), and what the update script relies on."""
from __future__ import annotations

import base64
import importlib.util
import json
import re
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from _world import svc, world  # noqa: F401  (fixture)
from services import release_manifest as rm

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/el-iguana/iguanaxterm_wapyt@sha256:" + "a" * 64
GOOD = {"version": "2.9.0", "published": 1, "updater": 1, "image": IMAGE,
        "guacd": "docker.io/guacamole/guacd:1.6.0@sha256:" + "b" * 64,
        "files": {"setup.exe": {"sha256": "c" * 64, "size": 5}}}


@pytest.fixture()
def key():
    private = Ed25519PrivateKey.generate()
    raw = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return private, base64.b64encode(raw).decode()


def signed(private, release) -> tuple[bytes, str]:
    data = json.dumps(release).encode()
    return data, base64.b64encode(private.sign(data)).decode()


def test_a_signed_manifest_is_accepted_and_nothing_else(key):
    private, public = key
    data, signature = signed(private, GOOD)
    assert rm.verify(data, signature, [public])["version"] == "2.9.0"
    assert rm.verify(data, signature, [rm.PUBLIC_KEYS[0], public]), "any listed key will do"
    for bad in ((data + b" ", signature), (data, "AAAA"), (data, "not base64!"), (data, "")):
        with pytest.raises(rm.Untrusted):
            rm.verify(*bad, [public])
    with pytest.raises(rm.Untrusted):
        rm.verify(data, signature)   # signed, but not by the key the app ships


@pytest.mark.parametrize("change", [
    {"version": "2.9.0; rm -rf /"}, {"version": "v2.9.0"}, {"version": "2.9.0\n"}, {"version": 2},
    {"image": "ghcr.io/x/y:latest"}, {"image": "ghcr.io/x/$(id)@sha256:" + "a" * 64},
    {"guacd": ""}, {"published": "1"}, {"updater": None},
    {"files": {"../setup.exe": {"sha256": "c" * 64, "size": 1}}},
    {"files": {"setup.exe": {"sha256": "c", "size": 1}}},
])
def test_signed_but_misshapen_is_refused(key, change):
    private, public = key
    with pytest.raises(rm.Untrusted):
        rm.verify(*signed(private, {**GOOD, **change}), [public])


def test_the_command_update_sh_runs(key, capsys):
    private, public = key
    data, signature = signed(private, GOOD)
    encoded = base64.b64encode(data).decode()
    assert rm.main([encoded, signature, "1", public]) == 0
    assert capsys.readouterr().out.splitlines()[:2] == ["version=2.9.0", f"image={IMAGE}"]
    assert rm.main([encoded, signature, "1"]) == 1
    assert "refused" in capsys.readouterr().err
    data, signature = signed(private, {**GOOD, "updater": 2})
    assert rm.main([base64.b64encode(data).decode(), signature, "1", public]) == 1
    assert "git pull" in capsys.readouterr().err


def test_newer():
    assert rm.newer("2.10.0", "2.9.9") and not rm.newer("2.9.0", "2.9.0") and not rm.newer("2.8.9", "2.9.0")


def test_the_script_can_install_what_is_released():
    script = (ROOT / "scripts/update.sh").read_text(encoding="utf-8")
    assert f"\nUPDATER={rm.UPDATER}\n" in script
    windows = (ROOT / "tools/windows/updater.py").read_text(encoding="utf-8")
    assert f"\nUPDATER = {rm.UPDATER}\n" in windows


def test_it_stands_alone():
    """Older versions' Python runs it from stdin, so it can't import the app."""
    source = (ROOT / "appcode/services/release_manifest.py").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(from|import) services", source, re.M)


def test_signing_reads_what_ships(tmp_path, key):
    spec = importlib.util.spec_from_file_location("sign", ROOT / "tools/release/sign.py")
    sign = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sign)
    setup = tmp_path / "setup.exe"
    setup.write_bytes(b"hello")
    private, public = key
    data = sign.manifest(IMAGE, [setup], 5)
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    release = rm.verify(data, sign.sign(data, pem), [public])
    from services.about import VERSION

    assert release["version"] == VERSION and release["files"]["setup.exe"]["size"] == 5
    assert release["guacd"] in (ROOT / "desktop/main.js").read_text(encoding="utf-8")


# ── the compose files ─────────────────────────────────────────────────────────


def test_nothing_mounts_the_engines_socket():
    """The app holds everyone's credentials; the socket is control of the host."""
    checked = [*ROOT.glob("compose*.yaml"), ROOT / "scripts/podman-run.sh", ROOT / "Containerfile"]
    assert len(checked) >= 5
    for path in checked:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"(docker|podman|containerd)\.sock|/run/(docker|podman)", text), path.name


def test_both_compose_files_use_the_released_image_and_can_still_build():
    for name in ("compose.yaml", "compose.host-network.yaml"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "image: ghcr.io/el-iguana/iguanaxterm_wapyt:latest" in text
        assert "dockerfile: Containerfile" in text
        assert "name: iguanaxterm-data" in text
        assert "GANXTERM_INSTALL: compose" in text


def test_backups_never_reach_git_or_an_image():
    for name in (".gitignore", ".dockerignore", ".containerignore"):
        assert "backups/" in (ROOT / name).read_text(encoding="utf-8").splitlines(), name


# ── what About tells an Admin ─────────────────────────────────────────────────


def test_only_admins_of_a_compose_install_are_told_how_to_update(world, monkeypatch):
    from services import release_check
    from services.about_service import AboutService

    _db, ids = world
    monkeypatch.setattr(release_check, "latest_release", lambda: {"newer": True, "latest": "9.9.9"})
    monkeypatch.delenv("GANXTERM_INSTALL", raising=False)
    assert "update" not in svc(AboutService, 1, "admin").latest()
    monkeypatch.setenv("GANXTERM_INSTALL", "compose")
    assert svc(AboutService, 1, "admin").latest()["update"]["command"] == "scripts/update.sh"
    # pam's session claims admin; the database says Power User.
    assert "update" not in svc(AboutService, ids["pam"], "admin").latest()
    monkeypatch.setattr(release_check, "latest_release", lambda: {"newer": False})
    assert "update" not in svc(AboutService, 1, "admin").latest()
