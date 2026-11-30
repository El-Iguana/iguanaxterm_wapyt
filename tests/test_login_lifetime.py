"""How long a login lasts (service.login_lifetime), and the prompt that renews it."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import service

ROOT = Path(__file__).resolve().parents[1]
IDLE, MOST = "GANXTERM_LOGIN_IDLE_HOURS", "GANXTERM_LOGIN_MAX_HOURS"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in (IDLE, MOST):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("idle, most, expected", [
    ("", "", (8 * 3600, 24 * 3600)),
    ("2", "", (2 * 3600, 24 * 3600)),
    ("720", "", (720 * 3600, 720 * 3600)),   # the local installs' default
    ("0.5", "1", (1800, 3600)),
    ("", "48", (8 * 3600, 48 * 3600)),
])
def test_hours_become_seconds(monkeypatch, idle, most, expected):
    monkeypatch.setenv(IDLE, idle)
    monkeypatch.setenv(MOST, most)
    assert service.login_lifetime() == expected


@pytest.mark.parametrize("idle, most", [
    ("x", ""), ("0", ""), ("-1", ""), ("nan", ""), ("inf", ""), ("99999", ""), ("8h", ""),
    ("10", "5"), ("", "x"), ("", "4"),
])
def test_bad_values_stop_the_start(monkeypatch, idle, most):
    monkeypatch.setenv(IDLE, idle)
    monkeypatch.setenv(MOST, most)
    with pytest.raises(SystemExit):
        service.login_lifetime()


def test_the_cookie_really_lasts_that_long(monkeypatch):
    """pytincture ignores AUTH_SESSION_* here, so check what it was given."""
    monkeypatch.setenv(IDLE, "2")
    seen = {}
    real = service.PytinctureConfig

    def spy(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(service, "PytinctureConfig", spy)
    service.build_app()
    assert seen["session_max_age_seconds"] == 7200
    assert seen["session_absolute_max_age_seconds"] == 24 * 3600


def test_both_local_installs_use_the_same_default():
    js = (ROOT / "desktop" / "main.js").read_text(encoding="utf-8")
    py = (ROOT / "tools" / "windows" / "launcher.py").read_text(encoding="utf-8")
    hours = re.search(r'LOCAL_LOGIN_HOURS = "(\d+)"', js).group(1)
    assert re.search(r'env.get\("GANXTERM_LOGIN_IDLE_HOURS"\) or "(\d+)"', py).group(1) == hours


def test_the_sign_in_route_the_prompt_uses_exists():
    """static/signin.js posts to pytincture's JSON login; an upgrade could move it."""
    from pytincture.backend import app as backend  # noqa: F401 - the module the app is built from
    source = Path(backend.__file__).read_text(encoding="utf-8")
    assert source.count('"/{application}/auth/mcp"') >= 2
    assert "login_csrf_token" in source
