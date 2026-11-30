"""
Smoke test for the sign-in prompt (``appcode/static/signin.js``).

    uv run --with playwright python tests/smoke/signin_smoke.py

Needs nothing running: it starts ``service.py`` with a one-minute login and a
telnet server that records every byte it is sent. Takes about five minutes,
most of it waiting for logins to expire.

1. an expired login asks for the password over the page, and the terminal
   behind it keeps running;
2. the prompt can't be escaped, and nothing typed in it reaches the terminal;
3. a wrong password says so; the right one carries on with the refused action;
4. connecting with an expired login asks first;
5. a prompt left open past pytincture's 35 s says the action was lost.
"""
from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "smoke"))
from harness import dismiss_password_nag, session_leaf  # noqa: E402

PASSWORD = "sw0rdfish-9"
results: list[tuple[str, bool]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""), flush=True)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Telnet(threading.Thread):
    """Greets, ticks once a second, and keeps what it receives."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.received = bytearray()
        self.connections = self.open = 0

    def run(self) -> None:
        while True:
            conn, _ = self.listener.accept()
            self.connections += 1
            self.open += 1
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn: socket.socket) -> None:
        conn.settimeout(1)
        tick = 0
        try:
            conn.sendall(b"hello\r\n")
            while True:
                try:
                    data = conn.recv(4096)
                    if not data:
                        return
                    self.received += data
                except socket.timeout:
                    tick += 1
                    conn.sendall(f"tick{tick} ".encode())
        except OSError:
            pass
        finally:
            self.open -= 1


def wait(test, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if test():
            return True
        time.sleep(0.3)
    return False


def main() -> int:
    target = Telnet()
    target.start()
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="ix-signin-") as data, sync_playwright() as pw:
        server = subprocess.Popen(
            [sys.executable, "service.py"], cwd=ROOT,
            env={**os.environ, "GANXTERM_DATA_DIR": data, "GANXTERM_BIND": "127.0.0.1", "PORT": str(port),
                 "GANXTERM_CANONICAL_ORIGIN": origin, "GANXTERM_ALLOWED_HOSTS": "", "GANXTERM_ADMIN_USER": "admin",
                 "GANXTERM_ADMIN_PASS": PASSWORD, "GANXTERM_UPDATE_CHECK": "off", "GANXTERM_GUACD": "",
                 "GANXTERM_LOGIN_IDLE_HOURS": "0.017", "GANXTERM_LOGIN_MAX_HOURS": "1"},
            stdout=open(Path(data) / "log", "wb"), stderr=subprocess.STDOUT)
        try:
            def up() -> bool:
                try:
                    return urllib.request.urlopen(origin + "/healthz", timeout=1).status == 200
                except OSError:
                    return False

            assert wait(up, 120), (Path(data) / "log").read_text()[-2000:]
            db = sqlite3.connect(Path(data) / "iguanaxterm.db")
            db.execute("INSERT INTO sessions (user_id, name, type, host, port) VALUES (1, 'tick-box', 'telnet', "
                       "'127.0.0.1', ?)", (target.port,))
            db.commit()
            db.close()

            page = pw.chromium.launch().new_page()
            navigations: list[str] = []
            page.on("framenavigated", lambda frame: navigations.append(frame.url))
            page.goto(origin + "/iguanaxterm/login")
            page.fill('input[name="email"]', "admin")
            page.fill('input[name="password"]', PASSWORD)
            page.click('input[type="submit"]')
            page.wait_for_selector(".wapyt-toolbar", timeout=180000)
            dismiss_password_nag(page)
            session_leaf(page, "tick-box").dblclick()
            check("a terminal opens", wait(lambda: target.open == 1, 30))
            page.wait_for_timeout(1500)
            navigations.clear()

            def expire() -> None:
                page.wait_for_timeout(66000)

            dialog = page.locator("dialog.ix-signin")
            expire()
            check("the terminal outlives the login", target.open == 1)
            check("nothing is asked until something needs the login", dialog.count() == 0)
            # A mode switch saves the layout: an ordinary BFF call.
            page.locator('.wapyt-toolbar-btn[data-group="mode"][data-id="tiled"]').click()
            dialog.wait_for(state="visible", timeout=15000)
            check("an expired login asks over the page", True)
            check("it names the account", dialog.locator("[name=username]").input_value() == "admin")

            target.received.clear()
            for _ in range(3):
                page.keyboard.press("Escape")
            check("Escape does not close it", dialog.is_visible())
            page.keyboard.type("wrong-Password1")
            page.keyboard.press("Enter")
            check("a wrong password says so",
                  wait(lambda: "not right" in dialog.locator(".ix-signin-error").inner_text(), 15))
            page.keyboard.type(PASSWORD)
            # What a click on the terminal behind it would hit.
            hit = page.evaluate("() => { const r = document.querySelector('.ix-pane').getBoundingClientRect();"
                                " return document.elementFromPoint(r.x + 5, r.y + 5)?.closest('dialog') !== null }")
            check("the page behind cannot be clicked", hit)
            with page.expect_response(lambda r: "LayoutService/save" in r.url and r.status == 200, timeout=20000):
                page.keyboard.press("Enter")
            check("the right one carries on with the refused call", True)
            dialog.wait_for(state="detached", timeout=10000)
            check("no keystroke reached the terminal", bytes(target.received) == b"", repr(bytes(target.received)))
            check("the page never navigated", navigations == [], str(navigations))
            check("the same terminal is still connected", target.open == 1 and target.connections == 1)
            page.locator(".xterm-helper-textarea").first.focus()
            page.keyboard.type("still here")
            check("and still takes input", wait(lambda: b"still here" in target.received, 10))

            expire()
            session_leaf(page, "tick-box").dblclick()
            dialog.wait_for(state="visible", timeout=15000)
            check("connecting with an expired login asks first", target.connections == 1)
            page.keyboard.type(PASSWORD)
            page.keyboard.press("Enter")
            check("... and then connects", wait(lambda: target.open == 2, 20))

            expire()
            page.locator('.wapyt-toolbar-btn[data-group="mode"][data-id="tabbed"]').click()
            dialog.wait_for(state="visible", timeout=15000)
            page.wait_for_timeout(38000)
            check("the prompt stays past the call's timeout", dialog.is_visible() and navigations == [])
            page.keyboard.type(PASSWORD)
            page.keyboard.press("Enter")
            dialog.wait_for(state="detached", timeout=15000)
            page.wait_for_timeout(500)
            check("it says the action was lost", "repeat it" in page.inner_text("body"))
            check("both terminals survived", target.open == 2 and navigations == [])

            page.wait_for_timeout(1500)  # the debounced layout save
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("[data-reconnect]", timeout=180000)
            dismiss_password_nag(page)
            check("a reload closes the old connections", wait(lambda: target.open == 0, 10))
            expire()
            page.locator("[data-reconnect]").first.click()
            dialog.wait_for(state="visible", timeout=15000)
            check("Reconnect with an expired login asks first", target.open == 0)
            page.keyboard.type(PASSWORD)
            page.keyboard.press("Enter")
            check("... and then reconnects that pane", wait(lambda: target.open == 1, 20))
            page.locator('.wapyt-toolbar-btn[data-id="reconnect_all"]').click()
            check("Reconnect all does the rest", wait(lambda: target.open == 2, 20))

        except Exception:
            print((Path(data) / "log").read_text(errors="replace")[-2500:])
            raise
        finally:
            server.terminate()
            server.wait(timeout=20)
    failed = [name for name, ok in results if not ok]
    print("ALL PASS" if not failed else f"{len(failed)} FAILED: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
