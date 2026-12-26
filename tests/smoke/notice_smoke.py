"""
Smoke test for the Admin's notice (#104).

    uv run --with playwright python tests/smoke/notice_smoke.py

Needs nothing running. An Admin and a User are signed in side by side; the
server is restarted for real. About three minutes, one of them waiting for a
login to expire.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "smoke"))
from harness import dismiss_password_nag  # noqa: E402

PASSWORD = "sw0rdfish-9"
results: list[bool] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""), flush=True)


def wait(test, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if test():
            return True
        time.sleep(0.3)
    return False


def main() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="ix-notice-") as data, sync_playwright() as pw:
        env = {**os.environ, "GANXTERM_DATA_DIR": data, "GANXTERM_BIND": "127.0.0.1", "PORT": str(port),
               "GANXTERM_CANONICAL_ORIGIN": origin, "GANXTERM_ALLOWED_HOSTS": "", "GANXTERM_ADMIN_USER": "admin",
               "GANXTERM_ADMIN_PASS": PASSWORD, "GANXTERM_UPDATE_CHECK": "off", "GANXTERM_GUACD": "",
               "GANXTERM_LOGIN_IDLE_HOURS": "0.017", "GANXTERM_LOGIN_MAX_HOURS": "1"}

        def start():
            server = subprocess.Popen([sys.executable, "service.py"], cwd=ROOT, env=env,
                                      stdout=open(Path(data) / "log", "ab"), stderr=subprocess.STDOUT)

            def up() -> bool:
                try:
                    return urllib.request.urlopen(origin + "/healthz", timeout=1).status == 200
                except OSError:
                    return False

            assert wait(up, 120), (Path(data) / "log").read_text()[-2000:]
            return server

        def manage(*args: str, **kwargs) -> str:
            return subprocess.run([sys.executable, "manage.py", *args], cwd=ROOT, env=env, check=True,
                                  text=True, capture_output=True, **kwargs).stdout

        server = start()
        try:
            manage("reset-password", "ula", "--create", "--password-stdin", input=PASSWORD + "\n")
            manage("set-role", "ula", "user")
            browser = pw.chromium.launch()

            def sign_in(name: str):
                page = browser.new_context().new_page()
                page.goto(origin + "/iguanaxterm/login")
                page.fill('input[name="email"]', name)
                page.fill('input[name="password"]', PASSWORD)
                page.click('input[type="submit"]')
                page.wait_for_selector(".wapyt-toolbar", timeout=180000)
                dismiss_password_nag(page)
                return page

            admin, ula = sign_in("admin"), sign_in("ula")
            banner = ula.locator("#ix-notice")
            check("no banner without a notice", not banner.is_visible())
            check("a User has no Notice button", not ula.locator('[data-ix-nav="notice"]').is_visible())

            admin.locator('[data-ix-nav="notice"]').click()
            admin.locator('textarea[name="message"], .wapyt-modal textarea').first.fill("Back <b>soon</b>")
            when = admin.evaluate("""() => { const d = new Date(Date.now() + 3600e3), p = (n) => String(n).padStart(2, '0');
                return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}` }""")
            admin.locator('input[type="datetime-local"]').fill(when)
            shot = os.environ.get("IX_SHOTS")
            if shot:
                admin.screenshot(path=f"{shot}/dialog.png")
            picker = admin.locator('input[type="datetime-local"]')
            picker.press("Tab"); picker.press("Backspace")   # empties one part, leaving it half filled
            admin.get_by_role("button", name="Post notice").click()
            check("a half-filled time is refused",
                  wait(lambda: "both a date and a time" in admin.locator(".wapyt-modal").inner_text(), 5))
            picker.fill(when)
            admin.get_by_role("button", name="Post notice").click()
            check("a User sees it without reloading", wait(banner.is_visible, 10))
            text = banner.inner_text()
            check("with the time and the text, as text", "restarts at" in text and "Back <b>soon</b>" in text, text)
            check("the Admin sees it too", wait(admin.locator("#ix-notice").is_visible, 10))
            box, space = banner.bounding_box(), ula.locator(".ix-workspace").bounding_box()
            check("it sits above the workspace, not over it", box["y"] + box["height"] <= space["y"] + 1)
            if shot:
                ula.screenshot(path=f"{shot}/banner.png")

            banner.locator("[data-notice-hide]").click()
            check("it can be hidden", not banner.is_visible())
            ula.reload()
            ula.wait_for_selector(".wapyt-toolbar", timeout=180000)
            check("a page opened later shows it", wait(banner.is_visible, 60))

            admin.locator('[data-ix-nav="notice"]').click()
            admin.get_by_role("button", name="Clear notice").click()
            check("clearing takes it down everywhere", wait(lambda: not banner.is_visible(), 10))

            manage("notice", "From the host", "--in", "1")
            check("one posted from the host arrives", wait(lambda: "From the host" in banner.inner_text(), 10))

            ula.wait_for_timeout(66000)   # both logins expire; nobody touches anything
            check("waiting for notices does not ask for the password",
                  ula.locator("dialog.ix-signin").count() == 0 and banner.is_visible())

            # Her login has expired, so after the restart her page is refused:
            # signing in again must bring the socket back at once.
            server.terminate()
            server.wait(30)
            server = start()
            fresh = sign_in("ula")
            fresh.wait_for_timeout(4000)
            check("the restart it announced takes it down", not fresh.locator("#ix-notice").is_visible())
            ula.locator('.wapyt-toolbar-btn[data-group="mode"][data-id="tiled"]').click()   # a BFF call
            ula.locator("dialog.ix-signin [name=password]").fill(PASSWORD)
            ula.keyboard.press("Enter")
            check("signing in again takes the old one down at once", wait(lambda: not banner.is_visible(), 8))
        finally:
            server.terminate()
            server.wait(30)
    print("ALL PASS" if all(results) else "FAILED")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
