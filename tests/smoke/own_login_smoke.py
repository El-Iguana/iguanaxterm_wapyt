"""
Each person logs in themselves on a shared site (#43), in the real page.

Starts its own app (port 8797, a new data dir) and its own FTPS target. Needs
the VNC target, which is also an SSH server (see README.md):

    podman run -d --name ix-vnctest -p 127.0.0.1:5900:5900 -p 127.0.0.1:2223:22 iguanaxterm-vnctest
    uv run --with pyftpdlib --with pyopenssl --with playwright python tests/smoke/own_login_smoke.py

pam's sites have wrong passwords of her own, so nothing here can work with the
owner's login. ula uses them:
  - the editor's switch is saved, and hidden for Telnet
  - SSH: asked first; cancelling opens nothing; a wrong password is asked again
    in the same pane; then the shell is ula's own, and Files needs no second login
  - "My login…" and "Forget my login" are in the menu, and forgetting asks again
  - remembered or not: signing out keeps the one and drops the other
  - FTP and VNC ask too, and VNC asks again after a wrong password
  - ula's passwords never come back to the page
"""
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT / "appcode")]
from harness import dismiss_password_nag, record_toasts, session_leaf, toast_text  # noqa: E402

PORT = 8797
APP = f"http://127.0.0.1:{PORT}/iguanaxterm/"
FORM = ".wapyt-modal-body:visible .ix-login-form"
results = []


def check(ok, label, detail=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}: {label}{('  -- ' + str(detail)[:300]) if detail and not ok else ''}", flush=True)


def seed(data):
    """pam (Power User) shares four sites with ula (User)."""
    os.environ["GANXTERM_DATA_DIR"] = data
    from services import db
    from services.session_service import SessionService
    from services.site_list_service import SiteListService
    from services.user_service import UserService

    db.init_db()

    def as_(service, user_id, role):
        return service({"user_id": user_id, "username": "x", "role": role})

    pam = as_(UserService, 1, "admin").create("pam", "pams-password", "power")["id"]
    ula = as_(UserService, pam, "power").create("ula", "ulas-password")["id"]
    sites = as_(SessionService, pam, "power")
    ids = [sites.save(name=name, host="127.0.0.1", port=port, session_type=kind, username="pam",
                      password="not-the-password", own_login=name != "box")["id"]
           for name, kind, port in (("box", "ssh", 2223), ("ftps", "ftp", 2121), ("desk", "vnc", 5900))]
    lists = as_(SiteListService, pam, "power")
    lab = lists.save(name="Lab", allow_files=True)["id"]
    lists.set_items(lab, ids)
    lists.set_members(lab, [ula])
    with db.get_db() as conn:
        conn.execute("UPDATE users SET must_change_pw = 0")


def sign_in(context, user, password):
    page = context.new_page()
    page.set_default_timeout(10000)   # a stuck step says so soon
    page.goto(APP, wait_until="domcontentloaded")
    page.fill('input[name="email"]', user)
    page.fill('input[name="password"]', password)
    page.click('input[type="submit"]')
    page.wait_for_selector(".wapyt-toolbar", timeout=180000)
    dismiss_password_nag(page)
    return page


def menu(page, name, pick=None):
    session_leaf(page, name).click(button="right")
    items = page.locator(".wapyt-tree-menu-item:visible")
    items.first.wait_for()
    names = [t.strip() for t in items.all_inner_texts()]
    if pick:
        items.filter(has_text=pick).first.click()
    else:
        page.keyboard.press("Escape")
    return names


def give(page, remember=None, **fields):
    form = page.locator(FORM)
    form.wait_for(timeout=20000)
    for name, value in fields.items():
        form.locator(f'[name="{name}"]').fill(value)
    if remember is not None:
        form.locator('[name="remember"]').set_checked(remember)
    dialog = form.element_handle()
    form.locator(".wapyt-form-button-primary").click()
    dialog.wait_for_element_state("hidden")   # or the next look finds this one


def asked(page, timeout=20000):
    try:
        page.locator(FORM).wait_for(timeout=timeout)
        return True
    except Exception:  # noqa: BLE001
        return False


def panes(page):
    return page.eval_on_selector_all(".ix-pane", "els => els.map(e => e.dataset.pane)")


def shell(page, pane, wanted="$"):
    try:
        page.wait_for_function(
            "([p, w]) => (document.querySelector(`#pane-term-${p} .xterm-rows`)?.innerText || '').includes(w)",
            arg=[pane, wanted], timeout=20000)
        return True
    except Exception:  # noqa: BLE001
        return False


def run(browser):
    context = browser.new_context(viewport={"width": 1500, "height": 950})
    record_toasts(context)
    pam = sign_in(context, "pam", "pams-password")
    menu(pam, "box", "Edit")
    form = pam.locator(".wapyt-modal-body:visible")
    form.locator('[name="own_login"]').wait_for()
    form.locator('[name="session_type"]').select_option("telnet")
    hidden = not form.locator('[name="own_login"]').is_visible()
    form.locator('[name="session_type"]').select_option("ssh")
    form.locator('[name="port"]').fill("2223")
    form.locator('[name="own_login"]').check()
    form.locator(".wapyt-form-button-primary").click()
    form.locator('[name="own_login"]').wait_for(state="hidden")
    menu(pam, "box", "Edit")
    form.locator('[name="own_login"]').wait_for()
    check(hidden and form.locator('[name="own_login"]').is_checked(),
          "the editor saves the switch, and hides it for Telnet")
    context.close()

    context = browser.new_context(viewport={"width": 1500, "height": 950})
    record_toasts(context)
    ula = sign_in(context, "ula", "ulas-password")
    errors, received = [], []
    ula.on("pageerror", lambda e: errors.append(str(e)))
    ula.on("console", lambda m: errors.append(m.text) if m.type == "error"
           and "WebSocket" not in m.text and "Failed when connecting" not in m.text else None)   # noVNC, refused

    def _body(response):
        if "/classcall/" in response.url or "bff" in response.url.lower():
            try:
                received.append(response.text())
            except Exception:  # noqa: BLE001 - streamed or gone
                pass

    ula.on("response", _body)

    names = menu(ula, "box")
    check("My login…" in names and "Forget my login" not in names and "Edit" not in names, "ula's menu", names)
    session_leaf(ula, "box").dblclick()
    check(asked(ula), "SSH: asked before connecting")
    ula.locator(FORM).locator("button", has_text="Cancel").click()
    ula.wait_for_timeout(800)
    check(panes(ula) == [], "cancelling opens nothing", panes(ula))

    session_leaf(ula, "box").dblclick()
    give(ula, username="testuser", password="wrong-one")
    ula.wait_for_function("() => document.querySelectorAll('.ix-pane').length === 1")
    pane = panes(ula)[0]
    again = asked(ula)
    intro = ula.locator(".ix-login-intro:visible").inner_text() if again else ""
    check(again and "refused" in intro and "127.0.0.1:2223" in intro, "a wrong password: asked again, and why", intro)
    check(ula.locator(FORM).locator('[name="username"]').input_value() == "testuser", "... with the username kept")
    give(ula, password="testpass", remember=False)
    check(shell(ula, pane) and panes(ula) == [pane], "the shell opens in the same pane", toast_text(ula))
    ula.click(f"#pane-term-{pane} .xterm-screen")
    ula.keyboard.type("echo I_AM_$(whoami)\n")
    check(shell(ula, pane, "I_AM_testuser"), "... and is ula's own login, not pam's")
    ula.click(f'.ix-pane-tab[data-pane="{pane}"][data-pane-tab="files"]')
    ula.wait_for_selector(f"#pane-files-{pane} .wapyt-datatable-table", timeout=20000)
    ula.wait_for_timeout(1500)
    crumbs = ula.locator(f"#pane-files-{pane}").inner_text()
    check(not ula.locator(FORM).count() and "testuser" in crumbs, "Files uses the same login", crumbs)

    names = menu(ula, "box", "Forget my login")
    ula.wait_for_timeout(1000)
    check("Forget my login" not in menu(ula, "box"), "a login can be forgotten", names)
    session_leaf(ula, "box").dblclick()
    check(asked(ula), "... and then it asks again")
    give(ula, username="testuser", password="testpass", remember=False)
    ula.wait_for_function("() => document.querySelectorAll('.ix-pane').length === 2")
    check(shell(ula, panes(ula)[-1]), "... and connects")

    menu(ula, "ftps", "Browse files")
    give(ula, username="testuser", password="wrong-one", remember=True)
    check(asked(ula) and "refused" in ula.locator(".ix-login-intro:visible").inner_text(),
          "FTP: a wrong password is asked again")
    give(ula, username="testuser", password="testpass", remember=True)
    try:
        ula.wait_for_selector(".wapyt-datatable-table:visible tr:has-text('share')", timeout=20000)
        listed = True
    except Exception:  # noqa: BLE001
        listed = False
    check(listed, "... and then its files are listed", toast_text(ula))

    session_leaf(ula, "desk").dblclick()
    asked(ula)
    check(not ula.locator(FORM).locator('[name="username"]').count(), "VNC: only a password is asked")
    give(ula, password="nope")
    check(asked(ula) and "refused" in ula.locator(".ix-login-intro:visible").inner_text(),
          "... a wrong one is asked again")
    give(ula, password="vncpass", remember=False)
    try:
        ula.wait_for_function(
            """() => [...document.querySelectorAll('.ix-vnc canvas')].some(c => {
                if (!c.width) return false;
                const d = c.getContext('2d').getImageData(5, 5, 1, 1).data;
                return d[0] + d[1] + d[2] > 0;
            })""", timeout=20000)
        drawn = True
    except Exception:  # noqa: BLE001
        drawn = False
    check(drawn, "... and the desktop shows", toast_text(ula))
    seen = "\n".join(received)
    check(received and "testpass" not in seen and "vncpass" not in seen and "wrong-one" not in seen,
          "no password comes back to the page", len(received))
    check(not errors, "no errors in the console", errors)

    ula.click('.wapyt-toolbar-btn[data-id="logout"]')
    ula.locator(".wapyt-message-button, .wapyt-modal button, button").filter(has_text="Sign out").last.click()
    ula.wait_for_selector('input[name="password"]', timeout=20000)
    ula.close()
    ula = sign_in(context, "ula", "ulas-password")
    ula.wait_for_timeout(1500)
    remembered = {name: "Forget my login" in menu(ula, name) for name in ("box", "ftps", "desk")}
    check(remembered == {"box": False, "ftps": True, "desk": False},
          "signing out drops the logins that weren't to be remembered", remembered)


def main():
    with tempfile.TemporaryDirectory(prefix="ix-own-login-") as work:
        data = f"{work}/data"
        seed(data)
        log = open(f"{work}/log", "w")
        env = {**os.environ, "GANXTERM_DATA_DIR": data, "PORT": str(PORT), "GANXTERM_UPDATE_CHECK": "off",
               "GANXTERM_DOWNLOAD_DIR": f"{work}/downloads"}
        started = [subprocess.Popen([sys.executable, *command], cwd=ROOT, env=env, stdout=log, stderr=log)
                   for command in (["service.py"], [str(HERE / "ftp_target.py"), f"{work}/ftp"])]
        try:
            for _ in range(120):
                try:
                    urllib.request.urlopen(APP, timeout=2)
                    break
                except OSError:
                    time.sleep(0.5)
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
                try:
                    run(browser)
                finally:
                    for context in browser.contexts:
                        for page in context.pages:
                            page.screenshot(path=os.environ.get("IX_SHOT", f"{work}/shot.png"))
                    browser.close()
        finally:
            for process in started:
                process.terminate()
                process.wait(timeout=20)
            log.close()
            if os.environ.get("IX_LOG"):
                Path(os.environ["IX_LOG"]).write_text(Path(f"{work}/log").read_text())
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
