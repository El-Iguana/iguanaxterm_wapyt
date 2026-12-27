"""
IguanaXterm — browser UI.

Runs in Pyodide. Everything here is client-side Python; anything touching a
host, a credential or the database goes through the BFF services in
``services/``, whose implementations are stripped from the module that reaches
the browser.

Two conventions that are easy to get wrong:

* **BFF calls use the generated ``*_async`` name.** ``SessionService().list()``
  is a blocking XHR (deprecated); ``await SessionService().list_async()`` is the
  awaitable one. Streaming exports are the exception — they are already async
  generators under their own name.
* **UI is built in ``load_ui``, not ``__init__``.** wapyt's ``LoadUICaller``
  metaclass calls ``load_ui()`` after construction; building in ``__init__`` as
  well renders everything twice.
"""
from __future__ import annotations

import asyncio
import html
import time
import traceback

import js
from pyodide.ffi import create_proxy, to_js

from wapyt import filetransfer, message
from wapyt import (
    CellConfig,
    ColumnConfig,
    DataTable,
    DataTableConfig,
    FieldConfig,
    Form,
    FormConfig,
    LayoutConfig,
    MainWindow,
    ModalConfig,
    ModalWindow,
    ProgressBar,
    ProgressBarConfig,
    SelectOption,
    TabConfig,
    TableAction,
    TabWidget,
    TabWidgetConfig,
    Terminal,
    TerminalConfig,
    TerminalTheme,
    ThemeEditor,
    ThemeEditorConfig,
    Toolbar,
    ToolbarButton,
    ToolbarConfig,
    ToolbarSeparator,
    ToolbarSpacer,
    ToolbarText,
    Tree,
    TreeAction,
    TreeConfig,
    TreeItem,
    restore_theme,
)

from services.about import LICENSE as ABOUT_LICENSE, RELEASES_URL, REPO, REPO_URL, VERSION, WIKI_URL
from services.about_service import AboutService
from services.downloads import DownloadService
from services.layout_service import LayoutService
from services.login_service import LoginService
from services.notice_service import NoticeService
from services.paths import (
    LOGIN_NEEDED,
    LOGIN_REFUSED,
    RDP_COLOR_DEPTHS,
    RDP_EFFECTS,
    RDP_KEYBOARDS,
    RDP_PERFORMANCE,
    RDP_PRESETS,
    RDP_RESIZE,
    RDP_SECURITY,
    SESSION_TYPES,
    LocalNames,
    breadcrumbs,
    numbered_name,
    own_login_fields,
    format_size,
    parent_path,
    session_caps,
    session_icon,
    windows_safe_name,
)
from services.session_service import SessionService
from services.sftp_service import SFTPService
from services.site_list_service import SiteListService
from services.user_service import UserService

# pytincture resolves the browser entrypoint by AST, and its MainWindow
# detection is hardcoded to dhxpyt.layout.MainWindow — it never matches a wapyt
# base. Without this declaration the app starts with HTTP 422.
APP_ENTRYPOINT = "IguanaXterm"

# Browser tab icon. pytincture reads this literal from the app module and
# resolves it against modules_path; .webp is among the types it serves.
APP_FAVICON = "static/el_iguana_avatar.webp"

UNSORTED = "Ungrouped"

# Where the theme editor keeps its theme and the light/dark choice, in this
# browser's localStorage.
_THEME_KEY = "iguanaxterm:theme"
_THEME_MODE_KEY = "iguanaxterm:mode"

# Slate, to match the stylesheet's --ix-term-bg (the AI Ecosystem console).
TERMINAL_THEME = TerminalTheme(
    background="#0f172a",
    foreground="#e2e8f0",
    cursor="#60a5fa",
    selection_background="#334155",
)

# Reconnect all: how long to wait for one pane before moving on, and the pause
# between dials. The pause gives a host's sshd a moment to retire the previous
# pre-auth connection before the next one arrives.
_RECONNECT_WAIT_SECONDS = 15
_RECONNECT_GAP_SECONDS = 0.3

# The X keysym for "v", replayed after a Ctrl+V has put the clipboard across.
_XK_V = 0x0076

# noVNC is ~70 ES modules on first use; give a slow link time to fetch them.
_NOVNC_LOAD_SECONDS = 30

# How often a server-side folder save is polled for progress.
_SAVE_POLL_SECONDS = 0.8

_TOOLBAR_BUTTONS = (
    ("new", "New", "mdi-plus-circle"),
    ("edit", "Edit", "mdi-pencil"),
    ("delete", "Delete", "mdi-delete"),
    ("|", "", ""),
    ("connect", "Connect", "mdi-connection"),
    ("sftp", "Files", "mdi-folder-network"),
)

# The sidebar's lower half, below the session tree: (heading, [(key, label,
# icon, tooltip)]). The keys are the old header-toolbar ids and go through the
# same _on_toolbar dispatch. "manage" is hidden for Users (#35), and its
# "notice" for everyone but Admins (#104).
_SIDEBAR_NAV = (
    ("manage", "Manage", (
        ("users", "Users", "mdi-account-group-outline", "Accounts and roles"),
        ("lists", "Site lists", "mdi-format-list-checks", "Share sites with people"),
        ("notice", "Notice", "mdi-bullhorn-outline", "Tell everyone about a planned restart"),
    )),
    ("you", "You", (
        ("saved", "Saved files", "mdi-tray-arrow-down", "Folders saved on the server"),
        ("password", "Password", "mdi-key-outline", "Change your password"),
        ("theme", "Theme", "mdi-palette-outline", "Light, dark and colours"),
        ("about", "About", "mdi-information-outline", "Version, wiki and releases"),
    )),
)


def _local_platform() -> dict:
    """
    What the downloading machine's filesystem will refuse.

    ``userAgentData.platform`` ("Windows", "macOS") where the browser has it,
    else the older ``navigator.platform`` ("Win32", "MacIntel"). Linux gets
    neither flag, and downloads keep their names untouched.
    """
    data = js.navigator.userAgentData
    platform = str(data.platform if data else js.navigator.platform or "").lower()
    windows = platform.startswith("win")
    return {"windows": windows, "case_insensitive": windows or "mac" in platform}


def _local_is_linux() -> bool:
    """Kept out of ``_local_platform``, whose dict is ``LocalNames(**...)``."""
    data = js.navigator.userAgentData
    return "linux" in str(data.platform if data else js.navigator.platform or "").lower()


_SAVE_DIALOGS_KEY = "ix-save-dialogs"


def _save_dialogs_usable() -> bool:
    """
    Whether downloads should go through the File System Access save dialogs.

    Not on Linux. Chromium refuses those dialogs anything under ``/var`` as
    "system files", and on Fedora Atomic (Bazzite, Silverblue, Kinoite)
    ``/home`` is a symlink to ``/var/home``, so every folder the user owns was
    refused. A refusal followed by Cancel reaches us as a plain cancel, so it
    cannot be told apart and fallen back from. Linux therefore gets the
    no-picker path: files through the browser's own download (which still
    asks where, if the browser is set to), folders saved on the server.

    ``localStorage["ix-save-dialogs"]`` set to ``"on"`` or ``"off"`` overrides
    the platform default, per browser: a Linux without the ``/var`` home can
    have the dialogs back, and the browser smoke tests (Linux, stubbed
    pickers) use it to reach the picker path.
    """
    if not filetransfer.capabilities().pickers:
        return False
    try:
        override = js.window.localStorage.getItem(_SAVE_DIALOGS_KEY)
    except Exception:  # storage blocked: fall through to the default
        override = None
    if override in ("on", "off"):
        return override == "on"
    return _in_desktop_app() or not _local_is_linux()


def _in_desktop_app() -> bool:
    """
    Whether this page is in IguanaXterm's Electron window (``desktop/``).

    That window answers Chromium's "system folder" refusals itself (it allows
    the user's home, ``/var/home`` included), so the save dialogs work there
    on Linux too.
    """
    try:
        return "Electron/" in str(js.navigator.userAgent)
    except Exception:
        return False


def _recovered(outcome) -> str:
    """Queue detail for a finished download that had to pick itself back up."""
    if outcome.restarted:
        return "done (file changed; restarted)"
    if outcome.retries:
        return f"done (resumed {outcome.retries}×)"
    return ""


# The CSRF cookie's name under service.py's cookie_namespace: __Host- over
# HTTPS, -dev- over loopback HTTP. Matched exactly, because another pytincture
# app on the same host has its own CSRF cookie, and sending that one fails
# every upload.
_CSRF_COOKIES = ("__Host-iguanaxterm-csrf", "iguanaxterm-dev-csrf")


def _csrf_token() -> str:
    """
    pytincture's CSRF cookie. Readable from script on purpose — echoing it back
    in a header is what makes it a CSRF defence.
    """
    for part in str(js.document.cookie).split(";"):
        name, _, value = part.strip().partition("=")
        if name in _CSRF_COOKIES:
            return str(js.decodeURIComponent(value))
    return ""


def _report(label: str) -> None:
    """
    Surface a failure from a fire-and-forget coroutine.

    ``asyncio.ensure_future`` swallows exceptions. The dhxpyt rewrite launched
    every BFF call that way with no handler, so its failures were completely
    silent — an empty tree and dead buttons, nothing in the console.
    """
    js.console.error(f"[iguanaxterm] {label} failed:\n{traceback.format_exc()}")


def _spawn(coro, label: str):
    """Run a coroutine detached, but never silently."""

    async def _guarded():
        try:
            await coro
        except Exception:  # noqa: BLE001 - last line of defence
            _report(label)

    return asyncio.ensure_future(_guarded())


class IguanaXterm(MainWindow):
    # No __init__: the LoadUICaller metaclass calls load_ui() after
    # construction, so defining both builds the UI twice.

    def load_ui(self) -> None:
        # Light or dark as last chosen in the theme editor (dark until then),
        # then any colours, radius and font saved there. Both live in this
        # browser's localStorage only.
        self._load_css()
        self._load_signin()
        self.set_theme(self._saved_mode())
        restore_theme(_THEME_KEY)
        # pytincture's bootstrap page leaves the tab title empty once the app
        # takes over, so the window identifies itself here.
        js.document.title = "IguanaXterm"

        self._sessions: list[dict] = []
        self._selected_id: int | None = None
        # A pane is one connection: its own terminal and its own file browser,
        # behind a two-entry tab strip. The workspace host (tabs today, a grid
        # later) only decides where a pane's root element lives.
        self._panes: dict[str, dict] = {}       # pane id -> pane state
        self._login_dialogs: dict[int, asyncio.Future] = {}   # site id -> open dialog (#43)
        # JS ResizeObserver per pane, disconnected when the pane closes.
        self._crumb_observers: dict = {}
        self._sftp_tabs: dict[str, dict] = {}   # pane id -> {table, session_id, path}
        self._tab_counter = 0
        self._mode = "tabbed"      # or "tiled"
        self._toolbar = None       # the header Toolbar, once _build_chrome runs
        self._restoring = False    # suppresses saves while rebuilding
        self._reconnecting_all = False
        self._reconnect_progress = ""  # the button's label while it runs
        self._novnc_task = None         # noVNC's one-time loader, once started
        self._paused_transfers: set = set()  # downloads waiting for Resume
        # (tab_id, transfer_id) -> {bar: wapyt ProgressBar, seen, total}
        self._queue_bars: dict = {}
        self._saved_location = ""  # where server-side saves land, as the person sees it
        self._save_task = None
        self._grid = None          # the GridStack instance, once loaded
        self._grid_proxies: list = []
        self._maximized: str | None = None
        self._me: dict = {}
        self._features: dict = {}      # SessionService.features(): {"rdp": bool}
        self._guac_task = None         # guacamole-common-js loader, once started
        self._release: dict = {}       # AboutService.latest(), once per load

        self._build_chrome()
        _spawn(self._load_identity(), "identity load")
        _spawn(self._check_release(), "release check")
        _spawn(self._boot_workspace(), "workspace boot")

    @staticmethod
    def _load_css() -> None:
        """
        The app's stylesheet (static/iguanaxterm.css), linked once.

        One file for everything wapyt does not draw, built on the AI Ecosystem
        dashboard's tokens, instead of <style> strings injected per dialog.
        The version is in the URL so a release's CSS is not served from cache.
        """
        if js.document.getElementById("ix-css"):
            return
        link = js.document.createElement("link")
        link.id = "ix-css"
        link.rel = "stylesheet"
        link.href = f"/static/iguanaxterm.css?v={VERSION}"
        js.document.head.appendChild(link)

    def _load_signin(self) -> None:
        """
        The sign-in prompt for an expired login (static/signin.js). It knows
        who to ask for once _load_identity has run.
        """
        script = js.document.createElement("script")
        script.src = f"/static/signin.js?v={VERSION}"
        js.document.head.appendChild(script)
        self._signed_in_at = 0.0

        def _done(lost) -> None:
            if getattr(js.window, "IxNotice", None):
                js.window.IxNotice.retry()   # refused while the login was expired
            if int(lost):
                self._toast("Signed in. Your last action gave up waiting; please repeat it.",
                            kind="warning")

        self._signin_proxy = create_proxy(_done)

    @staticmethod
    def _load_notice() -> None:
        """The Admin's notice (static/notice.js), once somebody is signed in."""
        script = js.document.createElement("script")
        script.src = f"/static/notice.js?v={VERSION}"
        js.document.head.appendChild(script)

    async def _signed_in(self, max_age: float = 0) -> None:
        """
        Ask for the password now if the login has expired.

        For what a 401 can't stop: a refused WebSocket says only that it
        failed, and an upload is an XHR. Any BFF call will do, and it renews
        the login too. Within ``max_age`` seconds of the last, skip it.
        """
        if max_age and time.monotonic() - self._signed_in_at < max_age:
            return
        try:
            await UserService().me_async()
        except Exception:  # noqa: BLE001 - what follows reports its own failure
            return
        self._signed_in_at = time.monotonic()

    async def _boot_workspace(self) -> None:
        # The layout names session ids, so the session list has to be in hand
        # before it can be validated against -- hence one coroutine rather than
        # two racing ones.
        await self._reload_sessions()
        await self._restore_layout()

    # ------------------------------------------------------------------
    # Chrome
    # ------------------------------------------------------------------

    def _build_chrome(self) -> None:
        self._toolbar = self.add_toolbar("mainwindow_header", self._toolbar_config())
        self._toolbar.on_click(self._on_toolbar_click)
        self._wire_toolbar()

        body = self.add_layout(
            "mainwindow",
            LayoutConfig(
                type="line",
                cols=[
                    CellConfig(id="sidebar", width="280px"),
                    CellConfig(id="workspace", width="100%"),
                ],
            ),
        )
        self.body = body

        # The sidebar is a brand header above the session tree. Built as HTML
        # because it is two static elements, then the Tree is mounted into the
        # host div below it.
        sidebar = body.get_cell("sidebar")
        sidebar_el = (
            sidebar.getContainer() if hasattr(sidebar, "getContainer") else sidebar
        )
        sidebar_el.innerHTML = (
            '<div class="ix-sidebar">'
            '  <div class="ix-brand">'
            # 128px WebP cropped to the head: the full portrait is 783KB and
            # would be fetched in its entirety to render a 36px avatar.
            '    <img class="ix-brand-logo" src="/static/el_iguana_avatar.webp"'
            '         alt="" width="36" height="36" decoding="async">'
            '    <div class="ix-brand-text">'
            '      <span class="ix-brand-name">IguanaXterm</span>'
            '      <span class="ix-brand-sub">SSH &middot; Telnet &middot; SFTP &middot; FTP &middot; VNC &middot; RDP</span>'
            '    </div>'
            '  </div>'
            '  <div class="ix-side-head"><span class="ix-heading">Sessions</span></div>'
            '  <div class="ix-sidebar-tree" id="ix-tree-host"></div>'
            f'  <nav class="ix-side-nav">{self._sidebar_nav_html()}</nav>'
            "</div>"
        )

        self.tree = Tree(
            TreeConfig(
                filterable=True,
                filter_placeholder="Filter sessions",
                empty_text="No saved sessions yet.\nUse New to add one.",
                context_actions=[
                    TreeAction("connect", "Connect", "mdi-connection", scope="leaf"),
                    TreeAction("sftp", "Browse files", "mdi-folder-network", scope="leaf",
                               requires=["files"]),
                    # Where each person logs in themselves (#43).
                    TreeAction("login", "My login…", "mdi-account-key", scope="leaf",
                               requires=["login"]),
                    TreeAction("forget_login", "Forget my login", "mdi-account-off", scope="leaf",
                               requires=["login_saved"]),
                    TreeAction(separator=True),
                    # Only on sites this account may change (#36): the server
                    # marks them, and refuses the rest anyway.
                    TreeAction("edit", "Edit", "mdi-pencil", scope="leaf",
                               requires=["editable"]),
                    TreeAction("forget_key", "Forget host key", "mdi-key-remove", scope="leaf",
                               requires=["forget"]),
                    TreeAction("delete", "Delete", "mdi-delete", scope="leaf", danger=True,
                               requires=["editable"]),
                ],
            ),
            root="#ix-tree-host",
        )
        self.tree.on_select(self._on_tree_select)
        self.tree.on_activate(lambda payload: self._connect(payload.get("id")))
        self.tree.on_action(self._on_tree_action)

        # Two hosts, one workspace. The TabWidget always holds a tab per pane
        # and is the source of truth for which panes exist; the grid mirrors it
        # while tiled. Switching modes moves pane roots between them and
        # nothing else, which is safe because a reparented xterm keeps its
        # buffer (tests/smoke/reparent_spike.py).
        workspace = body.get_cell("workspace")
        workspace_el = (
            workspace.getContainer() if hasattr(workspace, "getContainer") else workspace
        )
        workspace_el.innerHTML = (
            '<div class="ix-workspace-column">'
            # Filled in by static/notice.js (#104). Above the panes, not over
            # them, so it never covers a prompt.
            '<div class="ix-notice" id="ix-notice" role="status" hidden>'
            '  <span class="mdi mdi-bullhorn-outline"></span>'
            '  <span class="ix-notice-body"><b class="ix-notice-when"></b>'
            '    <span class="ix-notice-text"></span></span>'
            '  <button type="button" data-notice-hide title="Hide" aria-label="Hide this notice">'
            '    <span class="mdi mdi-close"></span></button>'
            '</div>'
            '<div class="ix-workspace">'
            '  <div class="ix-host" id="ix-tabs-host"></div>'
            '  <div class="ix-host" id="ix-grid-host" hidden>'
            '    <div class="grid-stack"></div>'
            '  </div>'
            # The home screen: shown by CSS alone whenever no pane is open
            # (no tab panel and no tile), so there is no state to keep in step.
            '  <div class="ix-home" id="ix-home"></div>'
            "</div></div>"
        )

        self.tabs = TabWidget(
            TabWidgetConfig(tabs=[]),
            container=js.document.getElementById("ix-tabs-host"),
        )
        self.tabs.on_change(self._on_tab_change)
        self.tabs.on_close(self._on_tab_close)
        self._render_home()

    @staticmethod
    def _sidebar_nav_html() -> str:
        """The sidebar's lower half: Manage and You, as plain buttons."""
        esc = html.escape
        parts = []
        for group, heading, entries in _SIDEBAR_NAV:
            parts.append(f'<span class="ix-heading" data-ix-nav-group="{group}">{esc(heading)}</span>')
            for key, label, icon, tip in entries:
                parts.append(
                    f'<button type="button" class="ix-nav" data-ix-nav="{key}"'
                    f' data-ix-nav-group="{group}" title="{esc(tip)}">'
                    f'<span class="mdi {icon}"></span><span>{esc(label)}</span></button>'
                )
        return "".join(parts)

    def _render_home(self) -> None:
        """
        The workspace's home screen: saved sessions as cards, one section per
        folder, like the AI Ecosystem dashboard's frontend cards. Re-rendered
        whenever the session list or the person's role changes.
        """
        home = js.document.getElementById("ix-home")
        if not home:
            return
        esc = html.escape
        role = self._me.get("role")
        can_manage = role in ("admin", "power")
        name = self._me.get("username") or ""

        groups: dict[str, list[dict]] = {}
        for session in self._sessions:
            key = (f"Shared · {session.get('list_name') or 'Shared'}"
                   if session.get("shared") else session.get("folder") or UNSORTED)
            groups.setdefault(key, []).append(session)

        def _card(session: dict) -> str:
            sid = int(session["id"])
            caps = self._caps(session)
            kind = str(session.get("type") or "ssh")
            user = session.get("username") or ""
            target = f"{user}@{session.get('host', '')}" if user else str(session.get("host", ""))
            if session.get("port"):
                target = f"{target}:{session['port']}"
            desc = session.get("description") or ""
            if session.get("shared"):
                desc = f"Shared by {session.get('owner') or 'someone'}" + (f" · {desc}" if desc else "")
            connect_label = "Open" if not (caps["terminal"] or caps["desktop"]) else "Connect"
            buttons = [
                f'<button type="button" class="ix-btn ix-primary" data-home-connect="{sid}">'
                f'<span class="mdi mdi-connection"></span>{connect_label}</button>'
            ]
            if caps["files"] and (caps["terminal"] or caps["desktop"]):
                buttons.append(
                    f'<button type="button" class="ix-btn" data-home-files="{sid}">'
                    '<span class="mdi mdi-folder-network-outline"></span>Files</button>')
            if session.get("editable"):
                buttons.append(
                    f'<button type="button" class="ix-btn ix-ghost" data-home-edit="{sid}"'
                    ' title="Edit this session"><span class="mdi mdi-pencil-outline"></span></button>')
            return (
                f'<div class="ix-card{" shared" if session.get("shared") else ""}"'
                f' data-home-card="{sid}" title="Double-click to connect">'
                '<div class="ix-card-head">'
                f'<span class="ix-card-icon mdi {session_icon(kind)}"></span>'
                '<div class="ix-card-titles">'
                f'<div class="ix-card-title">{esc(str(session.get("name", "")))}</div>'
                f'<div class="ix-card-sub">{esc(target)}</div></div>'
                f'<span class="ix-pill{" shared" if session.get("shared") else ""}">{esc(kind)}</span>'
                '</div>'
                + (f'<p class="ix-card-desc">{esc(desc)}</p>' if desc else "")
                + f'<div class="ix-card-actions">{"".join(buttons)}</div></div>'
            )

        sections = []
        own = sorted((k for k in groups if not k.startswith("Shared · ")), key=str.lower)
        shared = sorted((k for k in groups if k.startswith("Shared · ")), key=str.lower)
        for key in own + shared:
            items = groups[key]
            sections.append(
                '<section class="ix-home-section"><div class="ix-section-head">'
                f'<h2>{esc(key)}</h2><span class="ix-dim">{len(items)} '
                f'session{"s" if len(items) != 1 else ""}</span></div>'
                f'<div class="ix-grid">{"".join(_card(s) for s in items)}</div></section>'
            )
        if not sections:
            message_text = (
                "No saved sessions yet. Use <b>New</b> in the toolbar to add one."
                if can_manage else
                "No sites have been shared with you yet. Ask your administrator."
            )
            sections.append(
                '<div class="ix-empty"><span class="mdi mdi-server-network-outline"></span>'
                f"{message_text}</div>"
            )
        greeting = f"Welcome back, {esc(name)}" if name else "Sessions"
        home.innerHTML = (
            '<div class="ix-home-page">'
            f'<div class="ix-home-head"><h1>{greeting}</h1>'
            f'<span class="ix-dim">{len(self._sessions)} saved '
            f'session{"s" if len(self._sessions) != 1 else ""}</span></div>'
            + "".join(sections)
            + '<p class="ix-tip">Tip: double-click a card, or a session in the sidebar, to '
            "connect. Tabs and Tiles in the toolbar switch how open connections are laid out.</p>"
            "</div>"
        )

    def _toolbar_config(self) -> ToolbarConfig:
        items: list = []
        for key, label, icon in _TOOLBAR_BUTTONS:
            items.append(ToolbarSeparator() if key == "|" else ToolbarButton(key, label, icon))
        items += [
            ToolbarSpacer(),
            # Shown only while restored panes are waiting to be dialled
            # (_sync_reconnect_all), and relabelled with its progress.
            ToolbarButton(
                "reconnect_all", "Reconnect all", "mdi-connection", variant="primary",
                hidden=True, keep_label=True,
                tooltip="Dial every restored connection, one after another",
            ),
            ToolbarButton("tabbed", "Tabs", "mdi-table-row", group="mode", active=True,
                          show_label=False, tooltip="One connection at a time, in tabs"),
            ToolbarButton("tiled", "Tiles", "mdi-view-grid", group="mode",
                          show_label=False, tooltip="Tile connections in a resizable grid"),
            ToolbarSeparator(),
            # Shown by _check_release when a newer release is out; opens About.
            ToolbarButton("update", "Update", "mdi-arrow-up-circle", variant="accent", hidden=True),
            ToolbarText("user"),
            ToolbarButton("logout", "Logout", "mdi-logout", tooltip="Sign out"),
        ]
        return ToolbarConfig(items=items, label="IguanaXterm")

    def _on_toolbar_click(self, payload: dict) -> None:
        item = payload.get("id")
        if payload.get("group") == "mode":
            self._set_mode(item)
        elif item == "update":
            self._on_toolbar("about")
        else:
            self._on_toolbar(item)

    def _wire_toolbar(self) -> None:
        def _on_click(event) -> None:
            # A DOM miss arrives as JsNull, not None: `x is None` is always
            # False for it and the next attribute access raises. JsNull is
            # falsy, so test truthiness for anything coming back over the FFI.
            # The header toolbar is a wapyt Toolbar with its own on_click; this
            # one delegated listener covers the per-tab SFTP toolbars and the
            # pane chrome, so each new tab does not add a document-level handler.
            nav = event.target.closest("[data-ix-nav]")
            if nav:
                self._on_toolbar(nav.dataset.ixNav)
                return
            home_connect = event.target.closest("[data-home-connect]")
            if home_connect:
                self._connect(f"sess_{home_connect.dataset.homeConnect}")
                return
            home_files = event.target.closest("[data-home-files]")
            if home_files:
                self._open_sftp(int(home_files.dataset.homeFiles))
                return
            home_edit = event.target.closest("[data-home-edit]")
            if home_edit:
                _spawn(self._session_editor(int(home_edit.dataset.homeEdit)), "session editor")
                return

            sftp_button = event.target.closest("[data-sftp]")
            if sftp_button:
                self._sftp_click(sftp_button.dataset.sftp, sftp_button.dataset.tab)
                return

            pane_tab = event.target.closest("[data-pane-tab]")
            if pane_tab:
                self._pane_select(pane_tab.dataset.pane, pane_tab.dataset.paneTab)
                return

            clip_send = event.target.closest("[data-pane-clip-send]")
            if clip_send:
                _spawn(self._clipboard_to_desktop(clip_send.dataset.paneClipSend), "paste to desktop")
                return
            clip_take = event.target.closest("[data-pane-clip-take]")
            if clip_take:
                _spawn(self._clipboard_from_desktop(clip_take.dataset.paneClipTake), "copy from desktop")
                return

            cad = event.target.closest("[data-pane-cad]")
            if cad:
                pane = self._panes.get(cad.dataset.paneCad)
                if pane and pane.get("rfb") is not None:
                    pane["rfb"].sendCtrlAltDel()
                    pane["rfb"].focus()
                return

            win_key = event.target.closest("[data-pane-winkey]")
            if win_key:
                pane = self._panes.get(win_key.dataset.paneWinkey)
                if pane and pane.get("rfb") is not None:
                    pane["rfb"].sendWindowsKey()
                    pane["rfb"].focus()
                return
            mute = event.target.closest("[data-pane-mute]")
            if mute:
                self._toggle_mute(mute.dataset.paneMute)
                return
            full = event.target.closest("[data-pane-fullscreen]")
            if full:
                pane = self._panes.get(full.dataset.paneFullscreen)
                if pane and pane.get("rfb") is not None:
                    pane["rfb"].fullscreen()
                    pane["rfb"].focus()
                return

            maximizer = event.target.closest("[data-pane-max]")
            if maximizer:
                self._toggle_maximize(maximizer.dataset.paneMax)
                return

            closer = event.target.closest("[data-pane-close]")
            if closer:
                self._close_pane(closer.dataset.paneClose)
                return

            reconnect = event.target.closest("[data-reconnect]")
            if reconnect:
                _spawn(self._reconnect_signed_in(str(reconnect.dataset.reconnect)), "reconnect")

        self._toolbar_proxy = create_proxy(_on_click)
        js.document.addEventListener("click", self._toolbar_proxy)

        def _on_dblclick(event) -> None:
            card = event.target.closest("[data-home-card]")
            if card and not event.target.closest("button"):
                self._connect(f"sess_{card.dataset.homeCard}")

        self._dblclick_proxy = create_proxy(_on_dblclick)
        js.document.addEventListener("dblclick", self._dblclick_proxy)

        def _on_key(event) -> None:
            # Escape restores a maximized tile -- but never when the focus is
            # in a terminal. Escape belongs to the remote there: it is how you
            # leave insert mode in vim, and stealing it would make the editor
            # people actually use unusable. Use the button in that case.
            if event.key != "Escape" or not self._maximized:
                return
            target = event.target
            # The same goes for a remote desktop: Escape is the remote's key.
            if target and hasattr(target, "closest") and target.closest(".wapyt-terminal, .ix-vnc, .ix-rdp"):
                return
            self._toggle_maximize(self._maximized)

        self._key_proxy = create_proxy(_on_key)
        js.document.addEventListener("keydown", self._key_proxy)

    # ------------------------------------------------------------------
    # Identity and session list
    # ------------------------------------------------------------------

    async def _load_identity(self) -> None:
        self._me = await UserService().me_async()
        if getattr(js.window, "IxSignIn", None):
            js.window.IxSignIn.user = self._me.get("username", "")
            js.window.IxSignIn.ondone = self._signin_proxy
        try:
            self._features = await SessionService().features_async()
        except Exception:
            self._features = {}
        role = self._me.get("role")
        suffix = f" · {_ROLE_LABELS[role]}" if role in ("admin", "power") else ""
        self._toolbar.set_text("user", f"{self._me.get('username', '')}{suffix}")
        # Users can't set anyone up (#35) or change sites (#36).
        can_manage = role in ("admin", "power")
        for button in ("new", "edit", "delete"):
            self._toolbar.set_hidden(button, not can_manage)
        for element in js.document.querySelectorAll('[data-ix-nav-group="manage"]'):
            element.hidden = not can_manage
        for element in js.document.querySelectorAll('[data-ix-nav="notice"]'):
            element.hidden = role != "admin"
        self._load_notice()
        self._render_home()
        if not can_manage:
            self.tree.set_empty_text(
                "No sites have been shared with you yet.\nAsk your administrator."
            )
        if self._me.get("must_change_password"):
            self._password_nag()

    # ------------------------------------------------------------------
    # About, and the release check
    # ------------------------------------------------------------------

    async def _check_release(self) -> None:
        """
        Ask the server whether a newer release is out (``release_check``:
        cached there, and off with GANXTERM_UPDATE_CHECK=off) and, if so,
        show the toolbar badge. Quiet on any failure.
        """
        result = await AboutService().latest_async()
        self._release = dict(result) if result.get("ok") else {
            "checked": False, "reason": "unreachable", "error": result.get("error", "")}
        if self._release.get("newer"):
            self._toolbar.set_text("update", f"Update {self._release['latest']}")
            self._toolbar.set_tooltip("update", f"IguanaXterm {self._release['latest']} is out — see About")
            self._toolbar.set_hidden("update", False)
        status = js.document.getElementById("ix-about-update")
        if status:
            status.innerHTML = self._release_html()

    def _release_html(self) -> str:
        """The About dialog's line on the release check."""
        esc = html.escape
        release = self._release
        if not release:
            return '<span class="mdi mdi-loading mdi-spin"></span> Checking for a newer release…'
        if release.get("newer"):
            published = f" (released {esc(release['published'])})" if release.get("published") else ""
            return (
                f'<span class="mdi mdi-arrow-up-circle"></span> <b>IguanaXterm {esc(release["latest"])} '
                f'is out</b>{published}. <a href="{esc(release.get("url") or RELEASES_URL)}" '
                'target="_blank" rel="noopener">What\'s new and how to update</a>'
                + self._update_html(release.get("update"))
            )
        if release.get("checked"):
            return '<span class="mdi mdi-check-circle-outline"></span> This is the latest release.'
        if release.get("reason") == "off":
            return ('<span class="mdi mdi-minus-circle-outline"></span> Release checks are off '
                    "(GANXTERM_UPDATE_CHECK). "
                    f'<a href="{RELEASES_URL}" target="_blank" rel="noopener">See releases</a>')
        return ('<span class="mdi mdi-cloud-off-outline"></span> Could not check for a newer release. '
                f'<a href="{RELEASES_URL}" target="_blank" rel="noopener">See releases</a>')

    def _update_html(self, update: dict | None) -> str:
        """How this install is updated: by an Admin on the host, the Windows tray, or the desktop app."""
        if not update:
            return ""
        if update.get("tray"):
            return ('<div class="ix-about-how">To update, right-click the IguanaXterm icon by the clock '
                    "and choose <b>Check for updates…</b></div>")
        if update.get("app"):
            return ('<div class="ix-about-how"><a href="iguanaxterm-app://update" target="_blank">Update now…</a> '
                    "It says what will close, and asks first.</div>")
        return (f'<div class="ix-about-how">On a Linux or macOS host, run <code>{html.escape(update["command"])}</code>; '
                "for Windows, see INSTALL.md, section 7. "
                f"{html.escape(self._restart_closes(update))} "
                '<button type="button" class="ix-btn" data-ix-nav="notice">Tell everyone first</button></div>')

    def _about_dialog(self) -> None:
        # What a restart would end is asked again below: never show old counts.
        self._release.pop("update", None)
        esc = html.escape
        links = (
            ("mdi-book-open-variant", "Wiki", "How to use it", WIKI_URL),
            ("mdi-github", "Source", REPO, REPO_URL),
            ("mdi-tag-outline", "Releases", "Downloads and what changed", RELEASES_URL),
            ("mdi-bug-outline", "Issues", "Report a problem or ask for a feature",
             f"{REPO_URL}/issues"),
        )
        modal = ModalWindow(ModalConfig(dispose_on_close=True, title="About IguanaXterm", width=520, height=440))
        modal.body.innerHTML = (
            '<div class="ix-about">'
            '<div class="ix-about-head">'
            '<img class="ix-about-logo" src="/static/el_iguana_avatar.webp" alt="">'
            '<div><div class="ix-about-name">IguanaXterm '
            f'<span class="ix-about-version">{esc(VERSION)}</span></div>'
            '<div class="ix-about-sub">SSH, Telnet, SFTP, FTP, VNC and RDP in the browser · pytincture · wapyt · '
            f'{esc(ABOUT_LICENSE)} license</div></div></div>'
            f'<div class="ix-about-update" id="ix-about-update">{self._release_html()}</div>'
            '<div class="ix-about-rdp" id="ix-about-rdp">'
            '<span class="mdi mdi-microsoft-windows"></span> RDP: checking…</div>'
            '<div class="ix-about-links">' + "".join(
                f'<a class="ix-about-link" href="{esc(url)}" target="_blank" rel="noopener">'
                f'<span class="mdi {icon}"></span><span><b>{esc(label)}</b>'
                f'<small>{esc(hint)}</small></span></a>'
                for icon, label, hint, url in links
            ) + "</div></div>"
        )
        modal.show()
        _spawn(self._check_release(), "release check")
        _spawn(self._about_rdp(), "rdp status")

    def _theme_dialog(self) -> None:
        """wapyt's ThemeEditor: palettes, colours, radius and font, live on the page."""
        modal = ModalWindow(ModalConfig(dispose_on_close=True, title="Theme", width=720, height=680))
        editor = ThemeEditor(ThemeEditorConfig(storage_key=_THEME_KEY, title=None), container=modal.body)
        editor.on_mode(lambda e: self._remember_mode(e.get("mode")))
        modal.on_close(lambda _e: editor.destroy())
        modal.show()

    @staticmethod
    def _saved_mode() -> str:
        try:
            mode = js.window.localStorage.getItem(_THEME_MODE_KEY)
        except Exception:
            mode = None
        return mode if mode in ("light", "dark") else "dark"

    @staticmethod
    def _remember_mode(mode) -> None:
        if mode not in ("light", "dark"):
            return
        try:
            js.window.localStorage.setItem(_THEME_MODE_KEY, mode)
        except Exception:
            pass

    async def _about_rdp(self) -> None:
        """About's RDP line (#55): whether guacd answers, is down, or isn't set up."""
        try:
            status = (await AboutService().rdp_async()).get("status", "")
        except Exception:
            status = ""
        text = {
            "ready": "RDP: ready",
            "unreachable": "RDP: the guacd service isn't answering, so RDP desktops won't connect",
            "off": "RDP: not set up on this server (container installs only; see the wiki)",
        }.get(status, "RDP: couldn't check")
        line = js.document.getElementById("ix-about-rdp")
        if line:
            line.innerHTML = f'<span class="mdi mdi-microsoft-windows"></span> {html.escape(text)}'
            line.dataset.status = status

    def _password_nag(self) -> None:
        """
        Shown on every load while the password is one this person did not
        choose: the install default (change_me) or one an administrator set.
        """
        modal = ModalWindow(ModalConfig(dispose_on_close=True, title="Change your password",
                                        width=480, height=250))
        modal.body.innerHTML = (
            '<div class="ix-nag">'
            '<p><span class="mdi mdi-shield-alert-outline"></span> '
            "You are still using a password you did not choose: the default "
            "<code>change_me</code>, or one an administrator set for you. Anyone "
            "who knows it can sign in as you and open your saved sessions.</p>"
            "<p>IguanaXterm will ask again each time it loads until you change it.</p>"
            '<div class="ix-nag-actions">'
            '<button type="button" class="ix-sftp-btn" data-nag="later">Later</button>'
            '<button type="button" class="ix-sftp-btn ix-nag-primary" data-nag="change">'
            '<span class="mdi mdi-key"></span><span>Change password</span></button>'
            "</div></div>"
        )

        def _on_click(event) -> None:
            which = event.target.closest("[data-nag]")
            if not which:
                return
            modal.close()
            if str(which.getAttribute("data-nag")) == "change":
                self._password_dialog()

        self._nag_proxy = create_proxy(_on_click)
        modal.body.addEventListener("click", self._nag_proxy)
        modal.show()
        focus = modal.body.querySelector('[data-nag="change"]')
        if focus:
            focus.focus()

    def _on_terminal_error(self, payload: dict, pane_id: str) -> None:
        message = payload.get("message", "Error")
        if message in (LOGIN_NEEDED, LOGIN_REFUSED):
            _spawn(self._login_again(pane_id, message), "own login")
            return
        self._toast(message, kind="error")
        if message == _ACCESS_REMOVED:
            # The site was taken away (#41): drop it from the tree too.
            _spawn(self._reload_sessions(), "session reload")

    async def _desktop_dropped(self, name: str, session_id: int) -> None:
        """
        A desktop closed without warning. After the handshake RFB can't carry a
        reason, so look: if the site is gone from this person's list, access
        was taken away (#41); otherwise it is an ordinary drop.
        """
        await self._reload_sessions()
        if self._session(session_id) is None:
            self._toast(f"{name}: {_ACCESS_REMOVED}", kind="error")
        else:
            self._toast(f"{name}: the remote desktop disconnected.", kind="warning")

    async def _reload_sessions(self) -> None:
        self._sessions = await SessionService().list_async()
        self._rebuild_tree()

    def _rebuild_tree(self) -> None:
        """
        Rebuild the folder tree from the flat session list.

        The widget keys expansion by node id and keeps it across set_items, so
        reloading after a save does not collapse what the user had open.
        """
        folders: dict[str, list[dict]] = {}
        shared: dict[str, list[dict]] = {}
        for session in self._sessions:
            if session.get("shared"):
                shared.setdefault(session.get("list_name") or "Shared", []).append(session)
            else:
                folders.setdefault(session.get("folder") or UNSORTED, []).append(session)

        def _leaf(session: dict) -> TreeItem:
            # What the server says this person may do with the site (#36, #39):
            # the right-click entries require these flags.
            flags = [
                flag for flag, key in (
                    ("editable", "editable"), ("forget", "can_forget"), ("files", "files"),
                    ("login_saved", "login_saved"),
                ) if session.get(key)
            ]
            if session.get("shared") and session.get("own_login"):
                flags.append("login")
            return TreeItem(
                id=f"sess_{session['id']}",
                label=session["name"],
                icon=session_icon(session.get("type", "ssh")),
                tooltip=self._session_tooltip(session),
                data={"flags": flags},
            )

        items = []
        for folder in sorted(folders, key=str.lower):
            children = [_leaf(session) for session in folders[folder]]
            items.append(
                TreeItem(
                    id=f"folder_{folder}",
                    label=folder,
                    badge=len(children),
                    items=children,
                )
            )
        # Sites shared through site lists sit below the person's own folders,
        # one group per list (#39).
        for list_name in sorted(shared, key=str.lower):
            children = [_leaf(session) for session in shared[list_name]]
            items.append(
                TreeItem(
                    id=f"shared_{list_name}",
                    label=f"Shared · {list_name}",
                    icon="mdi-folder-account",
                    badge=len(children),
                    items=children,
                )
            )
        self.tree.set_items(items)
        self._render_home()

    @staticmethod
    def _session_tooltip(session: dict) -> str:
        user = session.get("username") or ""
        prefix = f"{user}@" if user else ""
        detail = f"{prefix}{session['host']}:{session['port']}"
        description = session.get("description") or ""
        if session.get("shared"):
            owner = session.get("owner") or "someone"
            description = f"Shared by {owner} in {session.get('list_name', '')}\n{description}"
        return f"{detail}\n{description}".strip()

    def _session(self, session_id: int | None) -> dict | None:
        return next((s for s in self._sessions if s["id"] == session_id), None)

    # RDP sound (#73): muted or not is a per-site choice kept in this browser
    # only. Storage can be missing or refuse (private windows), so it's
    # best-effort: sound on.
    @staticmethod
    def _muted(session_id: int) -> bool:
        try:
            return js.window.localStorage.getItem(f"ix-rdp-muted-{session_id}") == "1"
        except Exception:
            return False

    @staticmethod
    def _remember_muted(session_id: int, muted: bool) -> None:
        try:
            key = f"ix-rdp-muted-{session_id}"
            if muted:
                js.window.localStorage.setItem(key, "1")
            else:
                js.window.localStorage.removeItem(key)
        except Exception:
            pass

    @staticmethod
    def _mute_button(pane_id: str, muted: bool) -> str:
        icon, label, title = (
            ("mdi-volume-off", "Muted", "Sound is off. Click to hear the remote desktop")
            if muted else
            ("mdi-volume-high", "Sound", "Mute the remote desktop")
        )
        return (
            f'    <button type="button" class="ix-pane-cad" data-pane-mute="{pane_id}"'
            f'            aria-pressed="{"true" if muted else "false"}" title="{title}">'
            f'      <span class="mdi {icon}"></span><span>{label}</span></button>'
        )

    @staticmethod
    def _caps(session: dict) -> dict:
        """
        What a pane for this site offers: its type's capabilities, less the
        file browser when a site list withholds it (#39).
        """
        caps = dict(session_caps(session.get("type")))
        if session.get("type") == "rdp":
            # An RDP site's Files is its shared drive (#76); the server says.
            caps["files"] = bool(session.get("files"))
        else:
            caps["files"] = bool(caps["files"] and session.get("files", True))
        return caps

    @staticmethod
    def _no_files_reason(session: dict) -> str:
        if session_caps(session.get("type"))["files"]:
            return "The file browser isn't available on this shared site."
        return "This connection has no file browser."

    # ------------------------------------------------------------------
    # Tree and toolbar events
    # ------------------------------------------------------------------

    def _on_tree_select(self, payload: dict) -> None:
        node_id = str(payload.get("id") or "")
        self._selected_id = (
            int(node_id[5:]) if node_id.startswith("sess_") else None
        )

    def _on_tree_action(self, payload: dict) -> None:
        node_id = str(payload.get("id") or "")
        if not node_id.startswith("sess_"):
            return
        session_id = int(node_id[5:])
        self._selected_id = session_id
        action = payload.get("action")

        if action == "connect":
            self._connect(node_id)
        elif action == "sftp":
            self._open_sftp(session_id)
        elif action == "edit":
            _spawn(self._session_editor(session_id), "session editor")
        elif action == "delete":
            _spawn(self._confirm_delete(session_id), "session delete")
        elif action == "forget_key":
            _spawn(self._forget_host_key(session_id), "forget host key")
        elif action == "login":
            _spawn(self._ask_login(session_id), "own login")
        elif action == "forget_login":
            _spawn(self._forget_login(session_id), "forget login")

    def _on_toolbar(self, action: str) -> None:
        if action == "logout":
            _spawn(self._logout(), "logout")
        elif action == "new":
            _spawn(self._session_editor(None), "session editor")
        elif action == "users":
            _spawn(self._admin_panel(), "admin panel")
        elif action == "lists":
            _spawn(self._lists_panel(), "site lists")
        elif action == "notice":
            _spawn(self._notice_dialog(), "notice")
        elif action == "password":
            self._password_dialog()
        elif action == "about":
            self._about_dialog()
        elif action == "theme":
            self._theme_dialog()
        elif action == "saved":
            _spawn(self._saved_panel(), "saved files")
        elif action == "reconnect_all":
            _spawn(self._reconnect_all(), "reconnect all")
        elif self._selected_id is None:
            self._toast("Select a session first.", kind="warning")
        elif action in ("edit", "delete") and not (self._session(self._selected_id) or {}).get("editable"):
            self._toast("This site is shared with you; only its owner can change it.", kind="warning")
        elif action == "edit":
            _spawn(self._session_editor(self._selected_id), "session editor")
        elif action == "delete":
            _spawn(self._confirm_delete(self._selected_id), "session delete")
        elif action == "connect":
            self._connect(f"sess_{self._selected_id}")
        elif action == "sftp":
            self._open_sftp(self._selected_id)

    # ------------------------------------------------------------------
    # Terminals
    # ------------------------------------------------------------------

    async def _logout(self) -> None:
        """
        End the session and return to the login page.

        pytincture's logout is a POST that validates the CSRF header, so a link
        or a form submit cannot do it — the token has to travel in
        X-CSRF-Token, which only fetch can set. The cookie is deliberately not
        HttpOnly so the page can read it back.
        """
        open_panes = len(self._panes)
        if open_panes and not await message.confirm(
            f"Sign out and close {open_panes} open connection(s)?",
            title="Sign out", ok_text="Sign out",
        ):
            return

        js.window.IxSignIn.leaving = True
        try:
            await LoginService().signing_out_async()
        except Exception:
            pass   # the login may have expired; those logins expire too
        finally:
            js.window.IxSignIn.leaving = False
        application = str(js.window.location.pathname).strip("/").split("/")[0]
        options = js.Object.new()
        options.method = "POST"
        options.credentials = "same-origin"
        headers = js.Object.new()
        setattr(headers, "X-CSRF-Token", _csrf_token())
        options.headers = headers

        try:
            response = await js.fetch(f"/{application}/auth/logout", options)
        except Exception:
            self._toast("Could not sign out.", kind="error")
            return
        # 401: the login has expired, so there is nothing left to sign out of.
        if not response.ok and response.status != 401:
            self._toast("Could not sign out.", kind="error")
            return

        js.window.location.assign(f"/{application}/login")

    def _connect(self, node_id: str | None) -> None:
        """
        Open a pane for a session.

        A pane is one connection, not one saved session: connecting to the same
        host twice gives two panes with two shells, the way two terminal windows
        would.
        """
        if not node_id or not str(node_id).startswith("sess_"):
            return
        _spawn(self._connect_signed_in(int(str(node_id)[5:])), "connect")

    async def _connect_signed_in(self, session_id: int) -> None:
        await self._signed_in()
        if await self._have_login(session_id):
            self._open_pane(session_id)

    async def _open_files_signed_in(self, session_id: int) -> None:
        if await self._have_login(session_id):
            self._open_pane(session_id, focus="files")

    async def _reconnect_signed_in(self, pane_id: str) -> None:
        await self._signed_in()
        pane = self._panes.get(pane_id)
        if pane is not None and await self._have_login(pane["session_id"]):
            self._connect_pane(pane_id)

    # Sites where each person logs in themselves (#43). The page asks before
    # connecting when it knows, and again when the server says LOGIN_NEEDED or
    # LOGIN_REFUSED: the site may have changed since the page loaded.

    async def _have_login(self, session_id: int) -> bool:
        """Ask for this person's login if the site wants one. False: cancelled."""
        session = self._session(session_id) or {}
        if not (session.get("shared") and session.get("own_login")):
            return True
        state = await LoginService().state_async(session_id)
        return not state.get("needed") or await self._ask_login(session_id)

    async def _ask_login(self, session_id: int) -> bool:
        """The login dialog. Two panes on one site share a single dialog."""
        waiting = self._login_dialogs.get(session_id)
        if waiting is None:
            waiting = asyncio.ensure_future(self._login_dialog(session_id))
            self._login_dialogs[session_id] = waiting
            waiting.add_done_callback(lambda _done: self._login_dialogs.pop(session_id, None))
        return await asyncio.shield(waiting)

    async def _login_dialog(self, session_id: int) -> bool:
        state = await LoginService().state_async(session_id)
        if not state.get("asks"):
            # Not any more: the owner turned it off, or took the site away.
            await self._reload_sessions()
            return self._session(session_id) is not None
        wanted = own_login_fields(state["type"])
        kept = "Leave blank to use the one you gave before." if state["saved"] else None
        fields = []
        if "username" in wanted:
            fields.append(FieldConfig(
                id="username", label="Username", value=state["username"], autocomplete="off",
                required=state["type"] != "ftp",
                help="user, DOMAIN\\user or user@domain." if state["type"] == "rdp" else None))
        fields.append(FieldConfig(id="password", label="Password", type="password",
                                  autocomplete="new-password", help=kept))
        if "private_key" in wanted:
            fields += [
                FieldConfig(id="private_key", label="Or a private key (PEM)", type="textarea",
                            rows=4, placeholder="-----BEGIN OPENSSH PRIVATE KEY-----"),
                FieldConfig(id="passphrase", label="Key passphrase", type="password",
                            autocomplete="new-password", help="Only for an encrypted key."),
            ]
        fields.append(FieldConfig(
            id="remember", label="Remember my login", type="checkbox",
            value=state["remembered"],
            help="Saved encrypted on the server; nobody else can see or use it. "
                 "Otherwise it's gone when you sign out."))
        modal = ModalWindow(ModalConfig(
            title=f"Your login for {state['name']}", width=480,
            height=660 if "private_key" in wanted else 400 if "username" in wanted else 330,
            dispose_on_close=True))
        where = f"{state['host']}:{state['port']}"
        intro = (f"{where} refused your login. Check it and try again." if state["refused"]
                 else f"Used only to sign you in at {where}.")
        modal.body.innerHTML = (
            f'<p class="ix-login-intro">{html.escape(intro)}</p><div class="ix-login-form"></div>')
        form = Form(FormConfig(submit_text="Save", cancel_text="Cancel", fields=fields),
                    container=modal.body.querySelector(".ix-login-form"))
        answer = asyncio.get_event_loop().create_future()

        def _closed(_event) -> None:
            if not answer.done():
                answer.set_result(False)

        async def _save(values: dict) -> None:
            form.set_busy(True)
            try:
                result = await LoginService().save_async(
                    session_id,
                    **{name: values.get(name) or "" for name in wanted},
                    remember=bool(values.get("remember")),
                )
                if result.get("ok"):
                    if not answer.done():
                        answer.set_result(True)
                    modal.close()
                elif result.get("errors"):
                    form.set_errors(result["errors"])
                else:
                    form.set_error(None, result.get("error", "Could not save your login"))
            finally:
                form.set_busy(False)

        modal.on_close(_closed)
        form.on_cancel(lambda _payload: modal.close())
        form.on_submit(lambda values: _spawn(_save(values), "own login"))
        modal.show()
        form.focus_first()
        saved = await answer
        if saved:
            await self._reload_sessions()
        return saved

    async def _forget_login(self, session_id: int) -> None:
        await LoginService().forget_async(session_id)
        self._toast("Your login was forgotten; you'll be asked next time.", kind="success")
        await self._reload_sessions()

    async def _login_again(self, pane_id: str, reason: str) -> None:
        """The server wants (another) login for a pane: ask, then connect it."""
        pane = self._panes.get(pane_id)
        if pane is None:
            return
        session = self._session(pane["session_id"])
        if pane["terminal"] is not None:
            pane["terminal"].destroy()
            pane["terminal"] = None
        pane["dialled"] = False
        if session:
            self._show_reconnect(pane_id, session, note=reason)
        self._sync_reconnect_all()
        if await self._ask_login(pane["session_id"]):
            self._connect_pane(pane_id)

    def _open_pane(
        self,
        session_id: int,
        focus: str = "terminal",
        *,
        connect: bool = True,
        restore: dict | None = None,
    ) -> str | None:
        session = self._session(session_id)
        if session is None:
            return None

        caps = self._caps(session)
        if focus == "files" and not caps["files"]:
            self._toast(self._no_files_reason(session), kind="warning")
            focus = "terminal"
        if focus == "terminal" and not caps["terminal"] and not caps["desktop"]:
            focus = "files"  # SFTP and FTP profiles are files only

        self._tab_counter += 1
        pane_id = f"pane_{self._tab_counter}"
        self.tabs.add_tab(
            TabConfig(
                id=pane_id,
                title=session["name"],
                icon=session_icon(session.get("type", "ssh")),
                closable=True,
            )
        )

        cell = self.tabs.get_cell(pane_id)
        container = cell.getContainer() if hasattr(cell, "getContainer") else cell
        container.innerHTML = self._pane_html(pane_id, session, caps)

        self._panes[pane_id] = {
            "session_id": session_id,
            "name": session["name"],
            "terminal": None,
            # False until the pane is dialled; a restored pane waits here, and
            # Reconnect all works through exactly these.
            "dialled": False,
            "has_terminal": caps["terminal"],
            "has_files": caps["files"],
            # A remote desktop lives in the terminal panel, as a noVNC canvas.
            "has_desktop": caps["desktop"],
            "rfb": None,
            # Set for real by _pane_select once the pane is dialled.
            "tab": "terminal" if caps["terminal"] or caps["desktop"] else "files",
            "files_mounted": False,
            # A brand-new pane carries a size but no position, so GridStack
            # auto-places it. Giving it x=0,y=0 -- which a default geometry
            # does -- stacks every new tile under the last one instead of
            # filling the row. Only a restored pane names a position.
            "geometry": (
                {
                    "x": int(restore.get("x") or 0),
                    "y": int(restore.get("y") or 0),
                    "w": int(restore.get("w") or 6),
                    "h": int(restore.get("h") or 7),
                }
                if restore
                else {"w": 6, "h": 7}
            ),
            # Where a restored pane should end up once it is dialled.
            "restore": restore or None,
        }

        self.tabs.set_active(pane_id)
        if self._mode == "tiled":
            self._attach_to_grid(pane_id)

        if connect:
            self._connect_pane(pane_id)
            if focus == "files" and caps["terminal"] and caps["files"]:
                self._pane_select(pane_id, "files")
        else:
            self._show_reconnect(pane_id, session)

        self._schedule_layout_save()
        return pane_id

    def _connect_pane(self, pane_id: str) -> None:
        """Dial a pane's terminal, replacing any reconnect placeholder."""
        pane = self._panes.get(pane_id)
        if pane is None or pane["dialled"]:
            return

        host = js.document.getElementById(f"pane-term-{pane_id}")
        if not host:
            return
        host.innerHTML = ""
        pane["dialled"] = True
        # Resolved when the dial has an outcome either way; Reconnect all
        # waits on it before starting the next one.
        pane["settled"] = asyncio.get_event_loop().create_future()
        self._sync_reconnect_all()

        if pane["has_desktop"]:
            pane.pop("restore", None)
            _spawn(self._mount_desktop(pane_id), "remote desktop")
            return

        if not pane["has_terminal"]:
            # A files-only pane "dials" by opening its file browser. The
            # terminal panel only ever held the Reconnect placeholder.
            restore = pane.pop("restore", None)
            if restore:
                pane["restore_path"] = restore.get("path") or ""
            self._pane_select(pane_id, "files")
            return

        terminal = Terminal(
            TerminalConfig(
                ws_url=f"/ws/terminal/{pane['session_id']}",
                theme=TERMINAL_THEME,
                search=True,
                reconnect=True,
                # A tile can be dragged, and every frame that crosses a column
                # boundary is a TIOCSWINSZ on the remote: one measured 1.3s
                # drag sent 41 of them. Wait for the drag to settle instead.
                fit_debounce_ms=120,
            ),
            container=host,
        )
        terminal.on_error(lambda payload, pane_id=pane_id: self._on_terminal_error(payload, pane_id))
        # Ctrl+C copies a selection now, so say so: otherwise a copy and an
        # interrupt look the same until you paste.
        terminal.on_copy(lambda payload: self._toast(f"Copied {payload.get('chars', 0)} characters.", kind="success"))
        terminal.on_clipboard_error(
            lambda payload: self._toast(payload.get("message") or "Clipboard not available.", kind="error")
        )
        for bind in (terminal.on_connect, terminal.on_error,
                     terminal.on_disconnect, terminal.on_reconnect_failed):
            bind(lambda _payload, pane_id=pane_id: self._settle(pane_id))
        pane["terminal"] = terminal

        restore = pane.pop("restore", None)
        if restore and restore.get("tab") == "files" and pane["has_files"]:
            pane["restore_path"] = restore.get("path") or ""
            self._pane_select(pane_id, "files")
        else:
            terminal.fit()
            terminal.focus()

    async def _ensure_novnc(self) -> bool:
        """
        Load noVNC the first time a desktop opens, once, however many do.

        It is ES modules, so it goes in through a <script type="module"> that
        imports RFB and parks it on window (static/novnc-loader.js). A shared
        task, because a restored layout can mount several desktops at once and
        each would otherwise add its own copy of the loader.
        """
        if getattr(js.window, "IxRFB", None):
            return True
        if self._novnc_task is None:
            self._novnc_task = asyncio.ensure_future(self._load_novnc())
        loaded = await asyncio.shield(self._novnc_task)
        if not loaded:
            self._novnc_task = None  # let a later attempt retry
            self._toast("Could not load the remote desktop viewer.", kind="error")
        return loaded

    async def _load_novnc(self) -> bool:
        """
        Add the loader module and wait for ``window.IxRFB``.

        Not ``_load_asset``: its future hangs on the ``load`` event, and for this
        module script that event never reached the Python side, even though
        the module ran. Waiting for the global it sets is the condition that
        actually matters; ``error`` still fails fast.
        """
        failed = {"yes": False}
        script = js.document.createElement("script")
        script.type = "module"
        script.src = "/static/novnc-loader.js"
        script.addEventListener("error", create_proxy(lambda *_a: failed.update(yes=True)))
        js.document.head.appendChild(script)
        for _ in range(int(_NOVNC_LOAD_SECONDS / 0.1)):
            if getattr(js.window, "IxRFB", None):
                return True
            if failed["yes"]:
                return False
            await asyncio.sleep(0.1)
        return False

    async def _ensure_guacamole(self) -> bool:
        """
        Load guacamole-common-js and the RDP pane class, once, on first use.

        Two classic scripts, in order: the library, then static/rdp-pane.js,
        which defines ``window.IxRDP``. Waited for the same way as noVNC.
        """
        if getattr(js.window, "IxRDP", None):
            return True
        if self._guac_task is None:
            self._guac_task = asyncio.ensure_future(self._load_guacamole())
        loaded = await asyncio.shield(self._guac_task)
        if not loaded:
            self._guac_task = None
            self._toast("Could not load the remote desktop viewer.", kind="error")
        return loaded

    async def _load_guacamole(self) -> bool:
        failed = {"yes": False}
        for src, ready in (("/guacamole/guacamole-common.min.js", "Guacamole"),
                           ("/static/rdp-pane.js", "IxRDP")):
            if getattr(js.window, ready, None):
                continue
            script = js.document.createElement("script")
            script.src = src
            script.addEventListener("error", create_proxy(lambda *_a: failed.update(yes=True)))
            js.document.head.appendChild(script)
            for _ in range(int(_NOVNC_LOAD_SECONDS / 0.1)):
                if getattr(js.window, ready, None):
                    break
                if failed["yes"]:
                    return False
                await asyncio.sleep(0.1)
            else:
                return False
        return True

    async def _mount_desktop(self, pane_id: str) -> None:
        """
        Open a remote desktop in the pane's panel.

        noVNC talks RFB over /ws/vnc/<id>; the server does the VNC login and the
        tunnel, so the page never holds the password (see vnc_ws.py). The
        viewport scales to the tile, so resizing a tile resizes the picture,
        not the remote screen.
        """
        pane = self._panes.get(pane_id)
        host = js.document.getElementById(f"pane-term-{pane_id}")
        session = self._session(pane["session_id"]) if pane else None
        is_rdp = bool(session and session.get("type") == "rdp")
        loader = self._ensure_guacamole if is_rdp else self._ensure_novnc
        if pane is None or not host or not await loader():
            self._settle(pane_id)
            return
        scheme = "wss" if str(js.location.protocol) == "https:" else "ws"
        if is_rdp:
            # RDP (#58): Guacamole over /ws/rdp/<id>, the login done by the
            # relay. IxRDP answers the same calls and events as noVNC's RFB, so
            # everything below drives either. Its keyboard listens on the
            # screen element, so the Ctrl+V trick listens one level up.
            host.innerHTML = '<div class="ix-rdp" tabindex="0"></div>'
            screen = host.querySelector(".ix-rdp")
            rdp_options = (session.get("options") or {}) if session else {}
            rfb = js.window.IxRDP.new(
                screen, f"{scheme}://{js.location.host}/ws/rdp/{pane['session_id']}",
                to_js({"muted": self._muted(pane["session_id"]),
                       "hidpi": bool(rdp_options.get("hidpi", False)),
                       "printing": bool(rdp_options.get("printing", False))},
                      dict_converter=js.Object.fromEntries),
            )
            key_target = host
        else:
            host.innerHTML = '<div class="ix-vnc" tabindex="-1"></div>'
            screen = host.querySelector(".ix-vnc")
            url = f"{scheme}://{js.location.host}/ws/vnc/{pane['session_id']}"
            options = to_js({"wsProtocols": ["binary"]}, dict_converter=js.Object.fromEntries)
            rfb = js.window.IxRFB.new(screen, url, options)
            rfb.scaleViewport = True
            rfb.resizeSession = False
            rfb.focusOnClick = True
            rfb.background = "#0b1220"
            key_target = screen
        pane["rfb"] = rfb
        pane["is_rdp"] = is_rdp

        def _on_connect(_event) -> None:
            self._settle(pane_id)

        def _on_disconnect(event) -> None:
            self._settle(pane_id)
            current = self._panes.get(pane_id)
            if current is None or current.get("closing"):
                return
            # Dropped, refused or never reached: offer the same Reconnect a
            # restored pane has, and count it in Reconnect all again.
            clean = bool(getattr(event.detail, "clean", False))
            current["rfb"] = None
            current["dialled"] = False
            # noVNC fires securityfailure, then disconnect. The first carries
            # the reason (a refused password, an unreachable host, or the RDP
            # relay's "lost unexpectedly", #87); a generic "disconnected" here
            # would replace it before anyone could read it. The placeholder
            # keeps it after the toast has gone.
            refused = current.pop("refused", "")
            session = self._session(current["session_id"])
            if session:
                note = refused or ("" if clean else "The remote desktop disconnected.")
                self._show_reconnect(pane_id, session, note=note)
            if refused in (LOGIN_NEEDED, LOGIN_REFUSED):
                _spawn(self._login_again(pane_id, refused), "own login")
            elif refused:
                self._toast(f"{current['name']}: {refused}", kind="error")
            elif not clean:
                _spawn(
                    self._desktop_dropped(current["name"], current["session_id"]),
                    "desktop dropped",
                )
            self._sync_reconnect_all()

        def _on_security_failure(event) -> None:
            # The relay turns a refused VNC login into this, with the reason.
            reason = str(getattr(event.detail, "reason", "") or "Login refused")
            current = self._panes.get(pane_id)
            if current is not None:
                current["refused"] = reason   # shown by the disconnect that follows

        def _on_remote_clipboard(event) -> None:
            text = str(getattr(event.detail, "text", "") or "")
            current = self._panes.get(pane_id)
            if current is None or not text:
                return
            current["clip_pending"] = text
            _spawn(self._clipboard_from_desktop(pane_id, automatic=True), "desktop clipboard")

        def _on_printed(event) -> None:
            # The pane already downloaded it (#77); say so.
            name = str(getattr(event.detail, "filename", "") or "document.pdf")
            self._toast(f"Printed {name}: it's in your downloads.", kind="success")

        def _on_print_failed(event) -> None:
            self._toast(str(getattr(event.detail, "reason", "") or "Printing failed."),
                        kind="error")

        for name, handler in (
            ("connect", _on_connect),
            ("disconnect", _on_disconnect),
            ("securityfailure", _on_security_failure),
            ("clipboard", _on_remote_clipboard),
            ("printed", _on_printed),
            ("printfailed", _on_print_failed),
        ):
            proxy = create_proxy(handler)
            pane.setdefault("proxies", []).append(proxy)
            rfb.addEventListener(name, proxy)

        def _on_key(event) -> None:
            # Ctrl+V (Cmd+V on a Mac) inside the desktop: first hand the remote
            # this computer's clipboard, then pass the V on, so the remote app
            # pastes what was copied *here*. Caught in the capture phase, before
            # noVNC's own listener on its canvas; noVNC then never sees this V
            # go down, so it also ignores its release.
            if event.code != "KeyV" or event.altKey or not (event.ctrlKey or event.metaKey):
                return
            event.preventDefault()
            event.stopPropagation()
            _spawn(self._clipboard_to_desktop(pane_id, then_paste=True), "desktop paste")

        key_proxy = create_proxy(_on_key)
        pane.setdefault("proxies", []).append(key_proxy)
        key_target.addEventListener("keydown", key_proxy, True)
        if is_rdp:
            rfb.focus()

    def _toggle_mute(self, pane_id: str) -> None:
        """The pane's Sound / Muted button (#73)."""
        pane = self._panes.get(pane_id)
        if pane is None:
            return
        site = pane["session_id"]
        muted = not self._muted(site)
        self._remember_muted(site, muted)
        # It's per site, so every pane open on this site follows.
        for other_id, other in self._panes.items():
            if other.get("session_id") != site:
                continue
            if other.get("rfb") is not None and other.get("is_rdp"):
                other["rfb"].setMuted(muted)
            button = js.document.querySelector(f'[data-pane-mute="{other_id}"]')
            if button:
                button.outerHTML = self._mute_button(other_id, muted).strip()
        if pane.get("rfb") is not None:
            pane["rfb"].focus()

    async def _clipboard_to_desktop(self, pane_id: str, then_paste: bool = False) -> None:
        """
        Put this computer's clipboard on the remote desktop's clipboard.

        With ``then_paste`` (Ctrl+V inside the desktop) the V is replayed after
        it: the text and the keystroke go down the same socket in order, so the
        remote app pastes the new text, never the old. Reading the clipboard
        may ask the person once; if the browser refuses, the keystroke still
        goes through and pastes whatever the remote already had.
        """
        pane = self._panes.get(pane_id)
        rfb = pane.get("rfb") if pane else None
        if rfb is None:
            return
        text = None
        try:
            text = str(await js.navigator.clipboard.readText())
        except Exception:
            if not pane.get("clip_warned"):
                pane["clip_warned"] = True
                self._toast(
                    "The browser did not share its clipboard. Allow clipboard access "
                    "for this site to paste into the desktop.",
                    kind="warning",
                )
        if text:
            rfb.clipboardPasteFrom(text)
            pane["clip_sent"] = text
        if then_paste:
            if pane.get("is_rdp"):
                rfb.pasteShortcut()
            else:
                rfb.sendKey(_XK_V, "KeyV")
        elif text:
            self._toast("Sent to the desktop's clipboard. Paste there as usual.", kind="success")
        rfb.focus()

    async def _clipboard_from_desktop(self, pane_id: str, automatic: bool = False) -> None:
        """
        Take what the remote desktop copied into this computer's clipboard.

        Tried as soon as the desktop copies. A browser that insists on a click
        for clipboard writes gets the header's Copy from desktop button instead,
        which is that click.
        """
        pane = self._panes.get(pane_id)
        text = pane.get("clip_pending") if pane else None
        button = js.document.querySelector(f'[data-pane-clip-take="{pane_id}"]')
        if not text:
            return
        try:
            await js.navigator.clipboard.writeText(text)
        except Exception:
            if button:
                button.hidden = False
            if not automatic:
                self._toast("The browser refused to write the clipboard.", kind="error")
            return
        pane["clip_pending"] = None
        if button:
            button.hidden = True
        # The server echoes back what we just sent it; that is not news.
        if text != pane.get("clip_sent"):
            self._toast(f"Copied {len(text)} characters from the desktop.", kind="success")

    def _show_reconnect(self, pane_id: str, session: dict, note: str = "") -> None:
        """
        A restored pane, not yet dialled, or a dropped one (``note`` says why).

        Restoring a layout deliberately does not connect: N simultaneous SSH
        dials on page load is the pattern that trips MaxStartups and produces
        the banner resets ssh.py's retry exists to survive.
        """
        host = js.document.getElementById(f"pane-term-{pane_id}")
        if not host:
            return
        label = f"{session.get('username') or ''}@{session.get('host', '')}".lstrip("@")
        reason = f'  <div class="ix-reconnect-note">{html.escape(note)}</div>' if note else ""
        host.innerHTML = (
            f'<div class="ix-reconnect">'
            f'  <span class="mdi mdi-power-plug-off ix-reconnect-icon"></span>'
            f'  <div class="ix-reconnect-name">{html.escape(session["name"])}</div>'
            f'  <div class="ix-reconnect-host">{html.escape(label)}</div>'
            f"{reason}"
            f'  <button type="button" class="ix-reconnect-btn" data-reconnect="{pane_id}">'
            f'    <span class="mdi mdi-connection"></span><span>Reconnect</span></button>'
            f"</div>"
        )

    def _pane_html(self, pane_id: str, session: dict, caps: dict) -> str:
        """
        A pane's own chrome: a two-entry tab strip over two stacked panels.

        The panels are absolutely positioned siblings rather than one swapped
        element, so the terminal's host is created once and never replaced —
        remounting an xterm is what loses a buffer. A hidden panel has no size,
        so ``fit()`` skips it and the widget's ResizeObserver re-fits it on the
        way back in.
        """
        # The tab strip names the pane while tabbed; tiled, it is hidden and
        # this is the only place the connection's name appears.
        name = html.escape(session.get("name", ""))
        host = session.get("host", "")
        port = session.get("port")
        user = session.get("username") or ""
        label = f"{user}@{host}" if user else host
        if port and int(port) != caps["port"]:
            label = f"{label}:{port}"
        if not caps["terminal"]:
            label = f"{session.get('type', '').upper()} {label}"
        tunnel = self._session(int(session.get("via_session_id") or 0))
        if caps["desktop"] and tunnel:
            label = f"{label} via {tunnel['name']}"
        label = html.escape(label)  # names and hosts are stored text

        files_attrs = (
            "" if caps["files"] else ' disabled title="This connection has no file browser."'
        )
        # A files-only pane keeps the Terminal panel (the Reconnect placeholder
        # lives there) but not a button that could switch to it. A desktop pane
        # uses that same panel for its screen, and has no Files at all.
        term_attrs = "" if caps["terminal"] or caps["desktop"] else " hidden"
        if caps["desktop"] and not caps["files"]:
            files_attrs = " hidden"        # an RDP drive (#76) is the exception
        term_icon, term_label = (
            ("mdi-monitor", "Desktop") if caps["desktop"] else ("mdi-console-line", "Terminal")
        )
        # Ctrl+Alt+Del cannot be typed into a browser tab: the OS takes it.
        # Clipboard: Paste sends this computer's clipboard to the desktop (Ctrl+V
        # inside it does the same and then pastes); Copy appears only when the
        # desktop copied something the browser would not let us take unasked.
        cad = (
            f'    <button type="button" class="ix-pane-cad" data-pane-clip-send="{pane_id}"'
            f'            title="Send this computer\'s clipboard to the remote desktop">'
            f'      <span class="mdi mdi-clipboard-arrow-right-outline"></span><span>Paste to desktop</span></button>'
            f'    <button type="button" class="ix-pane-cad" data-pane-clip-take="{pane_id}" hidden'
            f'            title="The remote desktop copied something; take it into this computer\'s clipboard">'
            f'      <span class="mdi mdi-clipboard-arrow-left-outline"></span><span>Copy from desktop</span></button>'
            f'    <button type="button" class="ix-pane-cad" data-pane-cad="{pane_id}"'
            f'            title="Send Ctrl+Alt+Del to the remote desktop">'
            f'      <span class="mdi mdi-keyboard-variant"></span><span>Ctrl+Alt+Del</span></button>'
            if caps["desktop"] else ""
        )
        if session.get("type") == "rdp":
            # Keys the browser or this computer keeps for itself (#58).
            cad += (
                f'    <button type="button" class="ix-pane-cad" data-pane-winkey="{pane_id}"'
                f'            title="Send the Windows key (this computer keeps the real one)">'
                f'      <span class="mdi mdi-microsoft-windows"></span><span>Win</span></button>'
                f'    <button type="button" class="ix-pane-cad" data-pane-fullscreen="{pane_id}"'
                f'            title="Fill the screen with this desktop (Esc leaves)">'
                f'      <span class="mdi mdi-fullscreen"></span><span>Fullscreen</span></button>'
            )
            if (session.get("options") or {}).get("audio", True):
                # Sound (#73), muted per site in this browser only.
                cad += self._mute_button(pane_id, self._muted(session["id"]))
        return (
            f'<div class="ix-pane" data-pane="{pane_id}">'
            f'  <div class="ix-pane-tabs">'
            f'    <span class="ix-pane-grip mdi mdi-drag-vertical" title="Drag to move"></span>'
            f'    <span class="ix-pane-name" title="{name}">'
            f'      <span class="mdi {session_icon(session.get("type", "ssh"))}"></span>'
            f'      <span class="ix-pane-name-text">{name}</span></span>'
            f'    <button type="button" class="ix-pane-tab" data-pane-tab="terminal"'
            f'            data-pane="{pane_id}" aria-selected="true"{term_attrs}>'
            f'      <span class="mdi {term_icon}"></span><span>{term_label}</span></button>'
            f'    <button type="button" class="ix-pane-tab" data-pane-tab="files"'
            f'            data-pane="{pane_id}" aria-selected="false"{files_attrs}>'
            f'      <span class="mdi mdi-folder-network"></span><span>Files</span></button>'
            f'    <span class="ix-pane-spacer"></span>'
            f'{cad}'
            f'    <span class="ix-pane-host" title="{label}">{label}</span>'
            f'    <button type="button" class="ix-pane-max" data-pane-max="{pane_id}"'
            f'            title="Maximize this pane" aria-pressed="false">'
            f'      <span class="mdi mdi-arrow-expand"></span></button>'
            f'    <button type="button" class="ix-pane-close" data-pane-close="{pane_id}"'
            f'            title="Close this connection">&times;</button>'
            f'  </div>'
            f'  <div class="ix-pane-body">'
            f'    <div class="ix-pane-panel" data-panel="terminal" id="pane-term-{pane_id}"></div>'
            f'    <div class="ix-pane-panel" data-panel="files" id="pane-files-{pane_id}" hidden></div>'
            f'  </div>'
            f"</div>"
        )

    def _pane_select(self, pane_id: str, which: str) -> None:
        pane = self._panes.get(pane_id)
        if pane is None or which not in ("terminal", "files"):
            return
        if which == "files" and not pane["has_files"]:
            self._toast("This connection has no file browser.", kind="warning")
            return
        if which == "terminal" and not pane["has_terminal"]:
            return

        pane["tab"] = which
        for name, element_id in (
            ("terminal", f"pane-term-{pane_id}"),
            ("files", f"pane-files-{pane_id}"),
        ):
            button = js.document.querySelector(
                f'.ix-pane-tab[data-pane="{pane_id}"][data-pane-tab="{name}"]'
            )
            if button:
                button.setAttribute("aria-selected", "true" if name == which else "false")
            panel = js.document.getElementById(element_id)
            if panel:
                panel.hidden = name != which

        if which == "terminal":
            if pane["terminal"] is not None:
                pane["terminal"].fit()
                pane["terminal"].focus()
            elif pane.get("rfb") is not None:
                pane["rfb"].focus()
        elif not pane["files_mounted"]:
            # Mounted on first use, so a pane that is only ever a terminal never
            # dials SFTP at all.
            pane["files_mounted"] = True
            _spawn(self._mount_files(pane_id), "sftp mount")
        self._schedule_layout_save()

    async def _mount_files(self, pane_id: str) -> None:
        pane = self._panes.get(pane_id)
        if pane is None:
            return
        session_id = pane["session_id"]

        # Registering the hold before the first listing means two panes on one
        # host both count, and closing either leaves the other's channel up.
        result = await SFTPService().retain_async(session_id)
        if not result.get("ok"):
            self._toast(result.get("error", "Could not open SFTP"), kind="error")
            # Leave the pane on its terminal rather than on an empty panel, and
            # let a later click try again.
            pane["files_mounted"] = False
            self._pane_select(pane_id, "terminal")
            self._settle(pane_id)
            return
        pane["sftp_held"] = True

        panel = self._build_sftp_panel(
            js.document.getElementById(f"pane-files-{pane_id}"), pane_id
        )
        table = DataTable(
            DataTableConfig(
                columns=[
                    ColumnConfig(id="icon", header="", type="icon", width=34, sortable=False),
                    ColumnConfig(id="name", header="Name"),
                    ColumnConfig(id="size", header="Size", width=100, align="right", sort_by="size_bytes"),
                    ColumnConfig(id="modified", header="Modified", width=150, sort_by="mtime"),
                    ColumnConfig(id="permissions", header="Perms", width=80),
                ],
                id_field="id",
                selection="multi",
                filterable=True,
                filter_placeholder="Filter files",
                group_dirs_first="is_dir",
                sort_by="name",
                drop_upload=True,
                empty_text="Empty directory",
                context_actions=[
                    TableAction("download", "Download", "mdi-download"),
                    TableAction("rename", "Rename", "mdi-rename-box"),
                    TableAction(separator=True),
                    TableAction("delete", "Delete", "mdi-delete", danger=True),
                ],
            ),
            container=panel["table_cell"],
        )

        start_path = pane.pop("restore_path", "")
        self._sftp_tabs[pane_id] = {
            "table": table,
            "session_id": session_id,
            "path": start_path,
        }
        table.on_activate(lambda payload: self._sftp_activate(pane_id, payload))
        table.on_action(lambda payload: self._sftp_action(pane_id, payload))
        table.on_drop(lambda payload: self._sftp_upload(pane_id, payload))

        await self._sftp_navigate(pane_id, start_path)
        if not pane["has_terminal"]:
            # A files-only pane has no shell to wait for; its first listing,
            # success or not, is the end of its dial.
            self._settle(pane_id)

    def _on_tab_change(self, payload: dict) -> None:
        pane_id = payload.get("id") if isinstance(payload, dict) else payload
        pane = self._panes.get(pane_id)
        if pane is None or pane["tab"] != "terminal" or pane["terminal"] is None:
            return
        # A background pane is hidden, not unmounted, so its terminal has no
        # dimensions while inactive and skips fitting. Re-fit on the way back in
        # or the grid stays at whatever size it last measured.
        pane["terminal"].fit()
        pane["terminal"].focus()

    def _on_tab_close(self, payload: dict) -> None:
        pane_id = payload.get("id") if isinstance(payload, dict) else payload
        if self._maximized == pane_id:
            self._maximized = None
        pane = self._panes.pop(pane_id, None)
        if pane is None:
            return
        # Closed while Reconnect all was waiting on it: let it move on.
        settled = pane.get("settled")
        if settled is not None and not settled.done():
            settled.set_result(None)
        self._sync_reconnect_all()

        # Closing the pane must close the socket. The dhxpyt rewrite left every
        # terminal it ever opened running on the server. A restored pane that
        # was never dialled has nothing to close.
        if pane["terminal"] is not None:
            pane["terminal"].destroy()
        if pane.get("rfb") is not None:
            pane["closing"] = True    # so its disconnect is not offered a Reconnect
            pane["rfb"].disconnect()

        sftp = self._sftp_tabs.pop(pane_id, None)
        if sftp is not None:
            sftp["table"].destroy()
        for key in [k for k in self._queue_bars if k[0] == pane_id]:
            self._queue_bars.pop(key)    # their DOM goes with the pane
        observer = self._crumb_observers.pop(pane_id, None)
        if observer is not None:
            observer.disconnect()
        self._remove_grid_item(pane_id)
        self._schedule_layout_save()
        if pane.get("sftp_held"):
            # Drops this pane's hold only. Another pane on the same host keeps
            # the channel alive.
            _spawn(
                SFTPService().disconnect_async(pane["session_id"]),
                "sftp release",
            )

    # ------------------------------------------------------------------
    # Workspace mode: tabbed or tiled
    # ------------------------------------------------------------------

    async def _load_asset(self, tag: str, attrs: dict) -> bool:
        """Append a <script>/<link> and wait for it, without blocking the loop."""
        future = asyncio.get_event_loop().create_future()
        element = js.document.createElement(tag)
        for name, value in attrs.items():
            setattr(element, name, value)

        def _settle(ok: bool):
            def _handler(*_args) -> None:
                if not future.done():
                    future.set_result(ok)
            return create_proxy(_handler)

        element.addEventListener("load", _settle(True))
        element.addEventListener("error", _settle(False))
        js.document.head.appendChild(element)
        return await future

    async def _ensure_gridstack(self) -> bool:
        """
        Load the vendored GridStack the first time it is needed.

        Deferred rather than loaded at boot: someone who never tiles never pays
        for the 92KB, and the tabbed workspace is the default.
        """
        if getattr(js.window, "GridStack", None):
            return True
        await self._load_asset(
            "link", {"rel": "stylesheet", "href": "/gridstack/gridstack.min.css"}
        )
        loaded = await self._load_asset("script", {"src": "/gridstack/gridstack-all.js"})
        if not loaded or not getattr(js.window, "GridStack", None):
            self._toast("Could not load the tiling library.", kind="error")
            return False
        return True

    def _set_mode(self, mode: str) -> None:
        if mode == self._mode or mode not in ("tabbed", "tiled"):
            return
        if mode == "tiled":
            _spawn(self._go_tiled(), "workspace tile")
        else:
            self._go_tabbed()

    async def _go_tiled(self) -> None:
        if not await self._ensure_gridstack():
            # The Toolbar pressed "tiled" on click; put it back.
            self._sync_mode_buttons()
            return
        if self._mode == "tiled":
            return

        js.document.getElementById("ix-tabs-host").hidden = True
        js.document.getElementById("ix-grid-host").hidden = False

        if self._grid is None:
            options = js.Object.new()
            options.column = 12
            options.cellHeight = 56
            options.margin = 6
            options.float = False
            options.animate = False
            # Only the grip drags. The strip also holds the Terminal/Files
            # buttons, and a drag starting on one of those would eat the click.
            handle = js.Object.new()
            handle.handle = ".ix-pane-grip"
            options.draggable = handle
            self._grid = js.GridStack.init(
                options, js.document.querySelector("#ix-grid-host .grid-stack")
            )
            # Fitting during the drag is wasted work; the pane is mid-flight and
            # every intermediate size is thrown away.
            for event in ("resizestop", "dragstop", "change"):
                proxy = create_proxy(lambda *_args: self._on_grid_change())
                self._grid_proxies.append(proxy)
                self._grid.on(event, proxy)

        self._mode = "tiled"
        for pane_id in list(self._panes):
            self._attach_to_grid(pane_id)
        self._sync_mode_buttons()
        self._fit_visible_panes()
        self._schedule_layout_save()

    def _go_tabbed(self) -> None:
        # A maximized tile means nothing in a tabbed workspace, and leaving the
        # flag set would restore into a pane that is no longer in the grid.
        if self._maximized:
            self._toggle_maximize(self._maximized)
        for pane_id in list(self._panes):
            root = js.document.querySelector(f'.ix-pane[data-pane="{pane_id}"]')
            cell = self.tabs.get_cell(pane_id)
            target = cell.getContainer() if hasattr(cell, "getContainer") else cell
            if root and target:
                target.appendChild(root)
            self._remove_grid_item(pane_id)

        js.document.getElementById("ix-grid-host").hidden = True
        js.document.getElementById("ix-tabs-host").hidden = False
        self._mode = "tabbed"
        self._sync_mode_buttons()
        self._fit_visible_panes()
        self._schedule_layout_save()

    def _toggle_maximize(self, pane_id: str | None) -> None:
        """
        Zoom one tile to fill the workspace, or restore it.

        Deliberately presentational: the tile is overlaid with CSS and the grid
        model is not touched, so every other tile keeps its position and the
        saved layout is unaffected. Resizing the item to full width instead
        would reflow its neighbours and persist that reflow.
        """
        if pane_id not in self._panes:
            return
        target = None if self._maximized == pane_id else pane_id

        for candidate in self._panes:
            item = js.document.querySelector(
                f'#ix-grid-host .grid-stack-item[data-pane="{candidate}"]'
            )
            button = js.document.querySelector(f'[data-pane-max="{candidate}"]')
            on = candidate == target
            if item:
                if on:
                    item.dataset.maximized = "true"
                else:
                    item.removeAttribute("data-maximized")
            if button:
                button.setAttribute("aria-pressed", "true" if on else "false")
                button.title = "Restore this pane" if on else "Maximize this pane"
                icon = button.querySelector(".mdi")
                if icon:
                    icon.className = (
                        "mdi mdi-arrow-collapse" if on else "mdi mdi-arrow-expand"
                    )

        self._maximized = target
        if target:
            # A grid taller than its host can be scrolled; the maximized tile
            # is pinned to the top of it, so scroll there or it opens offscreen.
            host = js.document.getElementById("ix-grid-host")
            if host:
                host.scrollTop = 0
        self._fit_visible_panes()

    def _close_pane(self, pane_id: str) -> None:
        """
        Close from the pane's own button.

        The TabWidget emits `close` from its close button, not from
        removeTab, so the teardown has to be called directly or a tiled close
        would leak the terminal and its socket.
        """
        self._on_tab_close({"id": pane_id})
        self.tabs.remove_tab(pane_id)

    def _attach_to_grid(self, pane_id: str) -> None:
        """Give a pane a grid item and move its root inside it."""
        if self._grid is None:
            return
        root = js.document.querySelector(f'.ix-pane[data-pane="{pane_id}"]')
        if not root:
            return

        widget = js.document.createElement("div")
        widget.className = "grid-stack-item"
        geometry = self._panes.get(pane_id, {}).get("geometry") or {}
        widget.setAttribute("gs-w", str(geometry.get("w") or 6))
        widget.setAttribute("gs-h", str(geometry.get("h") or 7))
        if geometry.get("x") is not None and geometry.get("y") is not None:
            widget.setAttribute("gs-x", str(geometry["x"]))
            widget.setAttribute("gs-y", str(geometry["y"]))
        else:
            widget.setAttribute("gs-auto-position", "true")
        widget.dataset.pane = pane_id
        content = js.document.createElement("div")
        content.className = "grid-stack-item-content"
        widget.appendChild(content)

        # Move the pane root in first, then hand the finished element to
        # GridStack. `addWidget(HTMLElement)` was dropped in v11 — it warns and
        # builds its own element, which would leave this pane in a detached
        # node. `makeWidget` adopts an element that is already in the grid.
        content.appendChild(root)
        js.document.querySelector("#ix-grid-host .grid-stack").appendChild(widget)
        self._grid.makeWidget(widget)

    def _remove_grid_item(self, pane_id: str) -> None:
        if self._grid is None:
            return
        item = js.document.querySelector(
            f'#ix-grid-host .grid-stack-item[data-pane="{pane_id}"]'
        )
        if item:
            # removeDOM, but the pane root has already been moved out by the
            # caller when switching modes.
            self._grid.removeWidget(item, True)

    def _on_grid_change(self) -> None:
        self._fit_visible_panes()
        self._schedule_layout_save()

    def _fit_visible_panes(self) -> None:
        for pane in self._panes.values():
            if pane["tab"] == "terminal" and pane["terminal"] is not None:
                pane["terminal"].fit()

    # ------------------------------------------------------------------
    # Layout persistence
    # ------------------------------------------------------------------

    def _schedule_layout_save(self) -> None:
        """
        Coalesce saves.

        A grid drag fires `change` continuously and every pane tab click is a
        layout change too; without this, one drag would be a burst of BFF
        writes for a value only the last of which matters.
        """
        if self._restoring:
            return
        if self._save_task is not None:
            self._save_task.cancel()
        self._save_task = asyncio.ensure_future(self._save_layout_soon())

    async def _save_layout_soon(self) -> None:
        try:
            await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            return
        self._save_task = None
        try:
            await LayoutService().save_async(
                mode=self._mode, panes=self._collect_layout()
            )
        except Exception as error:  # a failed save must never break the UI
            print(f"[layout] save failed: {error}", flush=True)

    def _collect_layout(self) -> list:
        panes = []
        for pane_id, pane in self._panes.items():
            geometry = dict(pane.get("geometry") or {})
            item = js.document.querySelector(
                f'#ix-grid-host .grid-stack-item[data-pane="{pane_id}"]'
            )
            # gridstackNode is where GridStack keeps the live position; the
            # gs-* attributes lag behind a drag.
            node = getattr(item, "gridstackNode", None) if item else None
            if node:
                geometry = {
                    "x": int(node.x or 0),
                    "y": int(node.y or 0),
                    "w": int(node.w or 6),
                    "h": int(node.h or 7),
                }
                pane["geometry"] = geometry

            sftp = self._sftp_tabs.get(pane_id) or {}
            panes.append(
                {
                    "session_id": pane["session_id"],
                    "x": geometry.get("x", 0),
                    "y": geometry.get("y", 0),
                    "w": geometry.get("w", 6),
                    "h": geometry.get("h", 7),
                    "tab": pane["tab"],
                    "path": sftp.get("path", ""),
                }
            )
        return panes

    async def _restore_layout(self) -> None:
        result = await LayoutService().get_async()
        if not result.get("ok"):
            return
        specs = result.get("panes") or []
        if not specs:
            return

        self._restoring = True
        try:
            if result.get("mode") == "tiled":
                await self._go_tiled()
            for spec in specs:
                self._open_pane(
                    int(spec["session_id"]),
                    focus=spec.get("tab", "terminal"),
                    connect=False,
                    restore=spec,
                )
        finally:
            self._restoring = False

        self._sync_reconnect_all()
        restored = len(self._panes)
        if restored:
            self._toast(
                f"Restored {restored} connection(s). Reconnect one, "
                "or use Reconnect all in the toolbar.",
                kind="info",
            )

    # ------------------------------------------------------------------
    # Reconnect all
    # ------------------------------------------------------------------

    def _waiting_panes(self) -> list:
        return [pane_id for pane_id, pane in self._panes.items() if not pane["dialled"]]

    def _sync_reconnect_all(self) -> None:
        if self._toolbar is None:
            return
        waiting = len(self._waiting_panes())
        # Every dial re-syncs the button too, so the progress text lives in
        # state rather than being passed in, or the first dial clobbers it.
        self._toolbar.set_text(
            "reconnect_all",
            self._reconnect_progress if self._reconnecting_all else f"Reconnect all ({waiting})",
        )
        self._toolbar.set_disabled("reconnect_all", self._reconnecting_all)
        self._toolbar.set_hidden("reconnect_all", not (waiting or self._reconnecting_all))

    def _settle(self, pane_id: str) -> None:
        pane = self._panes.get(pane_id)
        settled = pane.get("settled") if pane else None
        if settled is not None and not settled.done():
            settled.set_result(None)

    async def _reconnect_all(self) -> None:
        """
        Dial every restored pane, one at a time.

        Not all at once. Restoring deliberately does not dial, because N
        simultaneous SSH handshakes to one host is what trips its MaxStartups
        and gets the banner reset -- and a burst from this button would do
        exactly the same. Each dial waits for its pane to connect or fail,
        capped so one dead host cannot stall the rest.
        """
        if self._reconnecting_all:
            return
        queue = self._waiting_panes()
        if not queue:
            return
        self._reconnecting_all = True
        try:
            await self._signed_in()
            for index, pane_id in enumerate(queue, start=1):
                pane = self._panes.get(pane_id)
                if pane is None or pane["dialled"]:
                    continue  # closed, or reconnected by hand meanwhile
                self._reconnect_progress = f"Reconnecting {index}/{len(queue)}…"
                self._sync_reconnect_all()
                if not await self._have_login(pane["session_id"]):
                    continue  # it keeps its own Reconnect
                self._connect_pane(pane_id)
                settled = pane.get("settled")
                if settled is not None:
                    try:
                        await asyncio.wait_for(asyncio.shield(settled), _RECONNECT_WAIT_SECONDS)
                    except asyncio.TimeoutError:
                        pass
                await asyncio.sleep(_RECONNECT_GAP_SECONDS)
        finally:
            self._reconnecting_all = False
            self._reconnect_progress = ""
            self._sync_reconnect_all()

    def _sync_mode_buttons(self) -> None:
        if self._toolbar is not None:
            self._toolbar.set_active(self._mode)

    # ------------------------------------------------------------------
    # SFTP
    # ------------------------------------------------------------------

    def _open_sftp(self, session_id: int) -> None:
        """
        Show a session's files.

        Reuses an open pane for that session rather than dialling a second
        connection just to browse; only when nothing is open does it start one.
        """
        session = self._session(session_id)
        if session is None:
            return
        if not self._caps(session)["files"]:
            self._toast(self._no_files_reason(session), kind="warning")
            return

        existing = next(
            (
                pane_id
                for pane_id, pane in self._panes.items()
                if pane["session_id"] == session_id
            ),
            None,
        )
        if existing:
            self.tabs.set_active(existing)
            self._pane_select(existing, "files")
            return

        _spawn(self._open_files_signed_in(session_id), "open files")

    def _build_sftp_panel(self, cell, tab_id: str) -> dict:
        """
        Build the SFTP panel chrome inside a pane's Files panel.

        The breadcrumb bar is plain HTML because wapyt has no breadcrumb widget
        and one path strip does not justify inventing one.
        """
        container = cell.getContainer() if hasattr(cell, "getContainer") else cell
        container.innerHTML = (
            f'<div class="ix-sftp">'
            f'  <div class="ix-sftp-bar">'
            f'    <button type="button" class="ix-sftp-btn" data-sftp="upload" data-tab="{tab_id}"'
            f'            title="Browse and pick individual files. Ctrl-click or '
            f'shift-click to select several.">'
            f'      <span class="mdi mdi-file-upload"></span><span>Upload files…</span></button>'
            f'    <button type="button" class="ix-sftp-btn" data-sftp="upload-folder" data-tab="{tab_id}"'
            f'            title="Upload an entire folder and everything inside it, '
            f'keeping its structure.">'
            f'      <span class="mdi mdi-folder-upload"></span><span>Upload folder…</span></button>'
            f'    <button type="button" class="ix-sftp-btn" data-sftp="download" data-tab="{tab_id}"'
            f'            title="Download the selected files or folders.">'
            f'      <span class="mdi mdi-download"></span><span>Download</span></button>'
            f'    <span class="ix-sftp-sep"></span>'
            f'    <button type="button" class="ix-sftp-btn" data-sftp="mkdir" data-tab="{tab_id}"'
            f'            title="Create a folder here.">'
            f'      <span class="mdi mdi-folder-plus"></span><span>New folder</span></button>'
            f'    <button type="button" class="ix-sftp-btn" data-sftp="refresh" data-tab="{tab_id}"'
            f'            title="Re-read this directory.">'
            f'      <span class="mdi mdi-refresh"></span><span>Refresh</span></button>'
            f'    <span class="ix-sftp-spacer"></span>'
            f'  </div>'
            f'  <div class="ix-sftp-note" id="note-{tab_id}">'
            f'    <span class="mdi mdi-alert-outline ix-sftp-note-icon"></span>'
            f'    <span class="ix-sftp-note-text"></span></div>'
            f'  <div class="ix-crumbs" id="crumbs-{tab_id}"></div>'
            f'  <div class="ix-sftp-table" id="table-{tab_id}"></div>'
            f'  <div class="ix-queue" id="queue-{tab_id}" hidden>'
            f'    <div class="ix-queue-head">'
            f'      <span class="ix-queue-title">Transfers</span>'
            f'      <button type="button" class="ix-queue-clear" data-sftp="clear-queue" '
            f'              data-tab="{tab_id}">Clear finished</button>'
            f'    </div>'
            f'    <div class="ix-queue-rows" id="queue-rows-{tab_id}"></div>'
            f'  </div>'
            f"</div>"
        )
        crumbs = js.document.getElementById(f"crumbs-{tab_id}")

        # Scrolling to the tail on navigation is not enough once panes can be
        # resized: a narrower pane keeps the old scroll offset and leaves the
        # middle of the path showing. Re-pin on resize, which is what a grid
        # drag does continuously.
        def _pin_crumbs(*_args) -> None:
            crumbs.scrollLeft = crumbs.scrollWidth

        observer = js.ResizeObserver.new(create_proxy(_pin_crumbs))
        observer.observe(crumbs)
        self._crumb_observers[tab_id] = observer

        return {
            "crumbs": crumbs,
            "table_cell": js.document.getElementById(f"table-{tab_id}"),
        }

    async def _sftp_navigate(self, tab_id: str, path: str) -> None:
        entry = self._sftp_tabs.get(tab_id)
        if entry is None:
            return
        entry["table"].set_busy(True)
        try:
            result = await SFTPService().list_dir_async(entry["session_id"], path)
        finally:
            entry["table"].set_busy(False)

        if result.get("error") in (LOGIN_NEEDED, LOGIN_REFUSED):
            if await self._ask_login(entry["session_id"]):
                await self._sftp_navigate(tab_id, path)
                return

        if result.get("ok") is False:
            entry["table"].set_rows([])
            entry["table"].set_empty_text(result.get("error", "Could not list directory"))
            self._toast(result.get("error", "Could not list directory"), kind="error")
            return

        entry["path"] = result["path"]
        entry["table"].set_rows(result["entries"])
        self._schedule_layout_save()
        self._render_crumbs(tab_id, result["path"])
        self._show_picker_note(tab_id)

    def _show_picker_note(self, tab_id: str) -> None:
        """
        Say up front when downloads cannot choose a destination.

        The text lives in its own span so a narrow pane can drop it and leave
        the warning icon, which carries the same words as a tooltip. Losing the
        warning entirely would be worse than losing the space.
        """
        note = js.document.getElementById(f"note-{tab_id}")
        if not note:  # JsNull, not None, when absent
            return
        text_el = note.querySelector(".ix-sftp-note-text")
        if not text_el or text_el.textContent:
            return
        if _save_dialogs_usable():
            return
        _spawn(self._fill_picker_note(note, text_el), "picker note")

    async def _fill_picker_note(self, note, text_el) -> None:
        """
        Name the actual reason, and where things will go instead.

        Brave is Chromium, so "use Chrome or Edge" misled: it has the dialog
        and switches it off. Whatever the reason, say that folders are saved
        on the server and where -- a folder download that silently lands in
        ~/Downloads/IguanaXterm is exactly what went unexplained before.
        """
        if not self._saved_location:
            answer = await DownloadService().location_async()
            self._saved_location = answer.get("location", "") if answer.get("ok") else ""
        where = self._saved_location or "the server's downloads folder"
        instead = f"Files go to your downloads folder; folders are saved in {where}."
        if not filetransfer.capabilities().secure_context:
            notice = f"Choosing where to save needs HTTPS (or 127.0.0.1). {instead}"
        elif filetransfer.capabilities().pickers and _local_is_linux():
            notice = (
                "On Linux this browser cannot choose where to save: it refuses "
                "folders under /var, which on Bazzite or Silverblue is all of "
                f"/home. {instead}"
            )
        # getattr, not js.navigator.brave: a missing JS property raises
        # AttributeError in Pyodide rather than reading as undefined.
        elif getattr(js.navigator, "brave", None):
            notice = (
                "Brave has the save dialog switched off: enable "
                "brave://flags/#file-system-access-api and relaunch to choose "
                f"where downloads go. Until then: {instead[0].lower()}{instead[1:]}"
            )
        else:
            notice = (
                "This browser cannot choose where to save (Chrome, Edge and "
                f"Chromium can). {instead}"
            )
        text_el.textContent = notice
        note.title = notice
        note.dataset.shown = "true"

    def _render_crumbs(self, tab_id: str, path: str) -> None:
        holder = js.document.getElementById(f"crumbs-{tab_id}")
        if not holder:  # JsNull, not None, when absent
            return

        holder.innerHTML = ""
        up = js.document.createElement("button")
        up.className = "ix-crumb ix-crumb-up"
        up.innerHTML = '<span class="mdi mdi-arrow-up"></span>'
        up.title = "Parent directory"
        up.addEventListener(
            "click",
            create_proxy(
                lambda _event: _spawn(
                    self._sftp_navigate(tab_id, parent_path(path)), "sftp navigate"
                )
            ),
        )
        holder.appendChild(up)

        for crumb in breadcrumbs(path):
            button = js.document.createElement("button")
            button.className = "ix-crumb"
            # textContent, not innerHTML: a remote directory can be named
            # anything at all.
            button.textContent = crumb["label"]
            target = crumb["path"]
            button.addEventListener(
                "click",
                create_proxy(
                    lambda _event, target=target: _spawn(
                        self._sftp_navigate(tab_id, target), "sftp navigate"
                    )
                ),
            )
            holder.appendChild(button)

        # The strip scrolls rather than wrapping, so a deep path in a narrow
        # pane costs one line instead of four. Scroll to the end: the directory
        # you are actually in is the last crumb, and it is the one worth seeing.
        holder.scrollLeft = holder.scrollWidth

    def _sftp_activate(self, tab_id: str, payload: dict) -> None:
        row = payload.get("row") or {}
        if row.get("is_dir"):
            _spawn(self._sftp_navigate(tab_id, row["id"]), "sftp navigate")
        else:
            self._sftp_download(tab_id, [row["id"]])

    def _sftp_action(self, tab_id: str, payload: dict) -> None:
        action = payload.get("action")
        selected = payload.get("selected") or []
        if not selected:
            return
        if action == "download":
            self._sftp_download(tab_id, selected)
        elif action == "delete":
            _spawn(self._sftp_delete(tab_id, selected), "sftp delete")
        elif action == "rename":
            self._sftp_rename(tab_id, selected[0])

    # ── Transfers ──────────────────────────────────────────────────────────
    #
    # Bytes never cross the FFI. wapyt.filetransfer pipes the network stream
    # straight into a chosen file handle, and uploads go from a File object to
    # XMLHttpRequest. Python picks what moves and renders progress.

    def _sftp_click(self, action: str, tab_id: str) -> None:
        """
        SFTP toolbar dispatch.

        The picker calls below MUST be the first await in their coroutine: the
        File System Access API needs transient user activation, and the first
        await consumes it. Anything fetched before the picker — a listing, a BFF
        call — loses the activation and the browser raises SecurityError on a
        perfectly valid setup.
        """
        if action == "upload":
            _spawn(self._upload_picked(tab_id, directory=False), "sftp upload")
        elif action == "upload-folder":
            _spawn(self._upload_picked(tab_id, directory=True), "sftp upload folder")
        elif action == "download":
            entry = self._sftp_tabs.get(tab_id)
            selected = entry["table"].get_selected_ids() if entry else []
            if not selected:
                self._toast("Select something to download first.", kind="warning")
                return
            _spawn(self._download(tab_id, selected), "sftp download")
        elif action == "mkdir":
            self._sftp_mkdir(tab_id)
        elif action == "refresh":
            entry = self._sftp_tabs.get(tab_id)
            if entry:
                _spawn(self._sftp_navigate(tab_id, entry["path"]), "sftp refresh")
        elif action == "clear-queue":
            self._queue_clear_finished(tab_id)

    def _download_url(self, session_id: int, path: str) -> str:
        return (
            f"/files/{session_id}/download?path={js.encodeURIComponent(path)}"
        )

    async def _download(self, tab_id: str, paths: list) -> None:
        entry = self._sftp_tabs.get(tab_id)
        if entry is None:
            return

        rows = [entry["table"].get_row(p) or {} for p in paths]
        files = [r for r in rows if r and not r.get("is_dir")]
        folders = [r for r in rows if r and r.get("is_dir")]
        # No usable pickers (Firefox, Linux -- see _save_dialogs_usable -- or a
        # misconfigured non-secure origin): fall back
        # to the browser's download directory and say so, rather than silently
        # doing something different. The original app learned this the hard way
        # — a silent fallback produced one Save-As dialog per file.
        if not _save_dialogs_usable():
            for row in files:
                filetransfer.download_via_anchor(
                    self._download_url(entry["session_id"], row["id"]), row["name"]
                )
            if files and not folders:
                self._toast(f"Sent {len(files)} file(s) to your downloads folder.", kind="success")
            # A folder cannot be written through this browser, so it is saved
            # on the server instead, and fetched from Saved files.
            for folder in folders:
                await self._save_to_server(tab_id, entry["session_id"], folder)
            return

        # One plain file gets a Save dialog with a pre-filled name; anything
        # else needs a destination folder to write into.
        if len(files) == 1 and not folders:
            row = files[0]
            suggested = row["name"]
            if _local_platform()["windows"]:
                suggested = windows_safe_name(suggested)
            chosen = await filetransfer.pick_save_file(suggested)
            if not chosen.ok:
                if not chosen.cancelled:
                    self._toast(chosen.error or "Could not open the save dialog.", kind="error")
                return
            await self._run_download_queue(
                tab_id, [(row["id"], row["name"], chosen.id, None)]
            )
            filetransfer.release(chosen.id)
            return

        chosen = await filetransfer.pick_folder()
        if not chosen.ok:
            if not chosen.cancelled:
                self._toast(chosen.error or "Could not open the folder picker.", kind="error")
            return

        jobs = [(row["id"], row["name"], None, row["name"]) for row in files]
        for folder in folders:
            found = await self._expand_folder(entry["session_id"], folder)
            if found is None:   # it said why
                filetransfer.release(chosen.id)
                return
            jobs.extend(found)

        if not jobs:
            self._toast("Nothing to download.", kind="warning")
            filetransfer.release(chosen.id)
            return

        # Map every local path before the first byte moves. A remote Linux
        # host allows names this machine may not (`a:b` on Windows), and a
        # case-insensitive disk would let `report.txt` silently overwrite
        # `Report.txt` -- the browser gives no warning of either.
        platform = _local_platform()
        names = LocalNames(**platform)
        jobs = [
            (remote, label, handle, names.map(relative) if relative else relative)
            for remote, label, handle, relative in jobs
        ]
        jobs, kept = await self._avoid_overwrites(chosen.id, jobs, platform["case_insensitive"])

        await self._run_download_queue(
            tab_id, jobs, folder_id=chosen.id, renamed=names.renamed, kept=kept
        )
        filetransfer.release(chosen.id)

    async def _avoid_overwrites(
        self, folder_id: str, jobs: list, case_insensitive: bool
    ) -> tuple[list, dict]:
        """
        Rename, not replace, what is already in the chosen folder.

        Writing a file creates it, and an existing one of the same name is
        replaced without a word. So every *top-level* item of the download --
        a folder, or a loose file -- that is already there becomes
        ``Amber (2)`` / ``readme (2).txt``, as a browser names a second
        download and as a server-side save does. Everything below a renamed
        folder then lands in a fresh folder: nothing is merged, nothing is
        replaced. Returns the rewritten jobs and ``{old: new}``.
        """
        tops: dict = {}
        for _remote, _label, _handle, relative in jobs:
            if relative:
                first, _, rest = relative.partition("/")
                tops[first] = tops.get(first, False) or bool(rest)

        def key(name: str) -> str:
            return name.casefold() if case_insensitive else name

        taken: set = set()
        renames: dict = {}
        for name, is_dir in tops.items():
            candidate, n = name, 1
            # Also clear of names this batch has already claimed.
            while key(candidate) in taken or await filetransfer.exists(folder_id, candidate):
                n += 1
                candidate = numbered_name(name, n, is_dir)
            taken.add(key(candidate))
            if candidate != name:
                renames[name] = candidate

        if not renames:
            return jobs, renames
        rewritten = []
        for remote, label, handle, relative in jobs:
            if relative:
                first, sep, rest = relative.partition("/")
                relative = renames.get(first, first) + sep + rest
            rewritten.append((remote, label, handle, relative))
        return rewritten, renames

    async def _save_to_server(self, tab_id: str, session_id: int, folder: dict) -> None:
        """
        Copy a remote folder into this user's downloads folder on the server.

        The copy is a server-side job, not a stream, because pytincture caps a
        stream at five minutes and a folder of photos outlasts that. This
        polls it; closing the page does not stop it.
        """
        started = await DownloadService().start_async(session_id, folder["id"])
        if not started.get("ok"):
            self._toast(started.get("error") or "Could not start saving the folder.", kind="error")
            return
        job = started["job"]
        job_id = job["id"]

        def _cancel() -> None:
            _spawn(DownloadService().cancel_async(job_id), "cancel server save")

        transfer_id = self._queue_add(
            tab_id, f"{folder['name']} → server", "download", on_cancel=_cancel
        )
        progress = self._queue_progress(tab_id, transfer_id)
        self._queue_note(tab_id, transfer_id, "saving on the server…")
        # Say at once that this is not going where a browser download goes.
        row = js.document.getElementById(f"{tab_id}-{transfer_id}")
        if row:
            row.title = f"Saving into {job.get('location', '')}"

        while job["state"] in ("walking", "copying"):
            if job["state"] == "walking":
                self._queue_note(tab_id, transfer_id, f"scanning… {job['files_total']} file(s)")
            elif job["bytes_total"]:
                progress(job["bytes_done"], job["bytes_total"])
            await asyncio.sleep(_SAVE_POLL_SECONDS)
            polled = await DownloadService().status_async(job_id)
            if not polled.get("ok"):
                self._queue_finish(tab_id, transfer_id, "failed", polled.get("error", ""))
                return
            job = polled["job"]

        # The place on disk, not just the app's own "Saved files": on a
        # local install that is a folder in your home you can open.
        where = job.get("location") or f"Saved files › {job['folder']}"
        if job["state"] == "done":
            detail = f"{job['files_done']} file(s) → {where}"
            if job["failed_count"]:
                detail += f", {job['failed_count']} failed"
            self._queue_finish(tab_id, transfer_id, "done", detail)
            self._toast(
                f"This browser cannot choose a folder, so it was saved to {where} "
                f"({job['files_done']} file(s)). Saved files lists it too.",
                kind="info",
            )
        elif job["state"] == "cancelled":
            self._queue_finish(tab_id, transfer_id, "cancelled",
                               f"cancelled after {job['files_done']} file(s)")
        else:
            self._queue_finish(tab_id, transfer_id, "failed", job.get("error") or "failed")

    async def _saved_panel(self) -> None:
        """Browse, fetch and delete what has been saved on the server."""
        modal = ModalWindow(ModalConfig(title="Saved files on the server", width=760, height=560))
        modal.body.innerHTML = (
            '<div class="ix-saved">'
            '  <div class="ix-saved-bar">'
            '    <button type="button" class="ix-sftp-btn" data-saved="up" title="Up one folder">'
            '      <span class="mdi mdi-arrow-up"></span></button>'
            '    <span class="ix-saved-path" id="ix-saved-path">/</span>'
            '    <button type="button" class="ix-sftp-btn" data-saved="download"'
            '            title="Download the selected files to this browser">'
            '      <span class="mdi mdi-download"></span><span>Download</span></button>'
            '    <button type="button" class="ix-sftp-btn" data-saved="delete"'
            '            title="Delete the selection from the server">'
            '      <span class="mdi mdi-delete"></span><span>Delete</span></button>'
            '  </div>'
            '  <div class="ix-saved-table" id="ix-saved-table"></div>'
            "</div>"
        )
        table = DataTable(
            DataTableConfig(
                columns=[
                    ColumnConfig(id="icon", header="", type="icon", width=34, sortable=False),
                    ColumnConfig(id="name", header="Name"),
                    ColumnConfig(id="size", header="Size", width=100, align="right", sort_by="size_bytes"),
                    ColumnConfig(id="modified", header="Modified", width=150, sort_by="mtime"),
                ],
                id_field="id",
                selection="multi",
                group_dirs_first="is_dir",
                sort_by="name",
                empty_text="Nothing saved yet. Folders downloaded in a browser that "
                           "cannot choose a destination are saved here.",
            ),
            container=js.document.getElementById("ix-saved-table"),
        )
        state = {"path": "/"}

        async def _show(path: str) -> None:
            listing = await DownloadService().list_async(path)
            if not listing.get("ok"):
                self._toast(listing.get("error") or "Could not read the downloads folder.", kind="error")
                return
            state["path"] = listing["path"]
            label = js.document.getElementById("ix-saved-path")
            if label:
                label.textContent = listing["path"]
            table.set_rows(listing["entries"])

        def _selected_rows() -> list:
            return [table.get_row(i) or {} for i in table.get_selected_ids()]

        async def _delete(rows: list) -> None:
            if not rows or not await message.confirm(
                f"Delete {len(rows)} item(s) from the server?\n\nThis cannot be undone.",
                title="Delete saved files", ok_text="Delete", danger=True,
            ):
                return
            result = await DownloadService().delete_async([r["id"] for r in rows])
            if not result.get("ok"):
                self._toast(result["failed"][0]["error"] if result.get("failed") else "Delete failed", kind="error")
            await _show(state["path"])

        def _on_click(event) -> None:
            button = event.target.closest("[data-saved]")
            if not button:
                return
            action = button.dataset.saved
            if action == "up":
                parent = state["path"].rstrip("/").rsplit("/", 1)[0] or "/"
                _spawn(_show(parent), "saved files up")
            elif action == "download":
                files = [r for r in _selected_rows() if r and not r.get("is_dir")]
                if not files:
                    self._toast("Select files to download. Open a folder to see its files.", kind="warning")
                    return
                for row in files:
                    filetransfer.download_via_anchor(
                        f"/downloads/file?path={js.encodeURIComponent(row['id'])}", row["name"]
                    )
            elif action == "delete":
                _spawn(_delete(_selected_rows()), "saved files delete")

        modal.body.addEventListener("click", create_proxy(_on_click))
        table.on_activate(
            lambda payload: _spawn(_show(payload["row"]["id"]), "saved files open")
            if (payload.get("row") or {}).get("is_dir") else None
        )
        modal.show()
        await _show("/")

    async def _expand_folder(self, session_id: int, folder: dict) -> list | None:
        """
        Walk a remote folder, streaming entries as they are found.

        SFTPService.walk is a @bff_stream, so the count moves while the remote
        walk is still running instead of hanging on a silent traversal.

        None if it stopped before the end: part of a folder would look like
        all of it.
        """
        parent = folder["id"].rstrip("/")
        base = folder["name"]
        jobs: list = []
        async for item in SFTPService().walk(session_id, folder["id"]):
            if item.get("error"):
                self._toast(item["error"].get("message", "Walk failed"), kind="error")
                continue
            if item.get("done"):
                return jobs
            remote = item["path"]
            relative = remote[len(parent) + 1:] if remote.startswith(parent + "/") else remote.rsplit("/", 1)[-1]
            jobs.append((remote, relative.rsplit("/", 1)[-1], None, f"{base}/{relative}"))
            self._toast(f"Scanning {base}… {len(jobs)} file(s)")
        return None

    async def _run_download_queue(
        self, tab_id: str, jobs: list, folder_id: str = "", renamed: int = 0,
        kept: dict | None = None,
    ) -> None:
        entry = self._sftp_tabs.get(tab_id)
        if entry is None:
            return
        session_id = entry["session_id"]
        done = 0
        paused = 0

        for remote, label, file_handle, relative in jobs:
            transfer_id = self._queue_add(tab_id, label, "download")
            url = self._download_url(session_id, remote)
            progress = self._queue_progress(tab_id, transfer_id)

            if file_handle:
                outcome = await filetransfer.save_file(
                    file_handle, url, transfer_id, progress
                )
            else:
                outcome = await filetransfer.save_into(
                    folder_id, relative, url, transfer_id, progress
                )

            if outcome.ok:
                done += 1
                self._queue_finish(tab_id, transfer_id, "done", _recovered(outcome))
            elif outcome.resumable:
                paused += 1
                self._queue_pause(tab_id, transfer_id, outcome.error)
            elif outcome.cancelled:
                self._queue_finish(tab_id, transfer_id, "cancelled")
            else:
                self._queue_finish(tab_id, transfer_id, "failed", outcome.error)

        summary = f"Downloaded {done} of {len(jobs)} file(s)."
        if paused:
            summary += f" {paused} lost the connection and paused; press Resume."
        if renamed:
            # One toast, not two: one finished download reads as one message.
            summary += (
                f" Renamed {renamed} name(s) this computer cannot store as "
                "they are on the server."
            )
        if kept:
            if len(kept) == 1:
                old, new = next(iter(kept.items()))
                summary += f" Saved “{old}” as “{new}”: one was already there."
            else:
                summary += (
                    f" {len(kept)} items were already there, so the new ones "
                    "were numbered instead of replacing them."
                )
        self._toast(summary, kind="success" if done == len(jobs) and not paused else "warning")

    # ── Upload ─────────────────────────────────────────────────────────────

    async def _upload_picked(self, tab_id: str, directory: bool) -> None:
        # First await in the handler, while user activation still holds.
        chosen = await filetransfer.pick_files(multiple=True, directory=directory)
        if not chosen.ok:
            if not chosen.cancelled:
                self._toast(chosen.error or "Could not open the file picker.", kind="error")
            return
        await self._run_upload_queue(tab_id, chosen.files)

    def _sftp_upload(self, tab_id: str, payload: dict) -> None:
        """Drag-and-drop upload: the table already holds the File handles."""
        entry = self._sftp_tabs.get(tab_id)
        if entry is None:
            return
        dropped = entry["table"].get_dropped_files()
        count = int(dropped.length) if hasattr(dropped, "length") else len(dropped)
        picked = [
            filetransfer.PickedFile(
                id=filetransfer.adopt(dropped[i]),
                name=dropped[i].name,
                size=int(dropped[i].size),
                path=dropped[i].name,
            )
            for i in range(count)
        ]
        _spawn(self._run_upload_queue(tab_id, picked), "sftp drop upload")

    async def _run_upload_queue(self, tab_id: str, files: list) -> None:
        entry = self._sftp_tabs.get(tab_id)
        if entry is None or not files:
            return
        url = f"/files/{entry['session_id']}/upload"
        done = 0

        for picked in files:
            if not picked.id:
                continue
            transfer_id = self._queue_add(tab_id, picked.name, "upload")
            fields = {"path": entry["path"]}
            # A directory pick carries the folder structure; the route recreates
            # it remotely rather than flattening everything into one directory.
            if picked.path and picked.path != picked.name:
                fields["relative_path"] = picked.path

            await self._signed_in(max_age=60)
            outcome = await filetransfer.upload(
                url, picked.id, fields, transfer_id,
                self._queue_progress(tab_id, transfer_id),
            )
            filetransfer.release(picked.id)

            if outcome.ok:
                done += 1
                self._queue_finish(tab_id, transfer_id, "done")
            elif outcome.cancelled:
                self._queue_finish(tab_id, transfer_id, "cancelled")
            else:
                self._queue_finish(tab_id, transfer_id, "failed", outcome.error)

        self._toast(f"Uploaded {done} of {len(files)} file(s).",
                    kind="success" if done == len(files) else "warning")
        await self._sftp_navigate(tab_id, entry["path"])

    def _sftp_mkdir(self, tab_id: str) -> None:
        entry = self._sftp_tabs.get(tab_id)
        if entry is None:
            return
        async def _run() -> None:
            name = await message.prompt(
                "Name of the new folder", title="New folder", ok_text="Create"
            )
            if not name:  # cancelled (None) or left empty
                return
            result = await SFTPService().mkdir_async(
                entry["session_id"], entry["path"], name
            )
            if not result.get("ok"):
                self._toast(result.get("error", "Could not create folder"), kind="error")
            await self._sftp_navigate(tab_id, entry["path"])

        _spawn(_run(), "sftp mkdir")

    # ── Transfer queue ─────────────────────────────────────────────────────
    #
    # Hand-built rather than a DataTable: progress updates land several times a
    # second, and DataTable re-renders every row on set_rows, which would thrash
    # the whole table. Here each row's own bar is mutated in place: a compact
    # wapyt ProgressBar, whose set_value only touches the fill width and the
    # value text. Rows keep data-state (done/failed/cancelled/paused) for the
    # row-level CSS and the smoke tests; the bar carries the colour.

    def _queue_add(self, tab_id: str, label: str, kind: str, on_cancel=None) -> str:
        self._transfer_seq = getattr(self, "_transfer_seq", 0) + 1
        transfer_id = f"tx{self._transfer_seq}"

        holder = js.document.getElementById(f"queue-{tab_id}")
        rows = js.document.getElementById(f"queue-rows-{tab_id}")
        if not holder or not rows:
            return transfer_id
        holder.hidden = False

        row = js.document.createElement("div")
        row.className = "ix-queue-row"
        row.id = f"{tab_id}-{transfer_id}"

        icon = js.document.createElement("span")
        icon.className = "mdi mdi-" + ("upload" if kind == "upload" else "download")
        row.appendChild(icon)

        slot = js.document.createElement("div")
        slot.className = "ix-queue-progress"
        row.appendChild(slot)
        # The label is the remote file name: ProgressBar sets it as text.
        bar = ProgressBar(
            ProgressBarConfig(label=label, compact=True, value_text="starting…"),
            container=slot,
        )
        self._queue_bars[(tab_id, transfer_id)] = {"bar": bar, "seen": 0, "total": 0}
        row.title = label

        stop = js.document.createElement("button")
        stop.type = "button"
        stop.className = "ix-queue-cancel"
        stop.textContent = "×"
        stop.title = "Cancel"
        # A browser transfer is cancelled in the page; a copy running on the
        # server is cancelled there, by whoever started the row.
        cancel = on_cancel or (lambda: self._cancel_transfer(tab_id, transfer_id))
        stop.addEventListener("click", create_proxy(lambda _e: cancel()))
        row.appendChild(stop)

        rows.appendChild(row)
        return transfer_id

    def _queue_progress(self, tab_id: str, transfer_id: str):
        def _update(seen: int, total: int) -> None:
            entry = self._queue_bars.get((tab_id, transfer_id))
            if entry is None:
                return
            entry["seen"], entry["total"] = seen, total
            bar = entry["bar"]
            if total:
                pct = max(0, min(100, int(seen * 100 / total)))
                bar.set_indeterminate(False)
                bar.set_value(seen, total, text=f"{pct}%  {format_size(seen)}")
            else:
                # No Content-Length: report bytes moved instead of a percentage.
                bar.set_indeterminate(True)
                bar.set_value(0, text=format_size(seen))

        return _update

    # Row states -> ProgressBar states. A cancelled row keeps the neutral bar;
    # the row CSS dims it.
    _BAR_STATES = {"done": "done", "failed": "error", "paused": "paused"}

    def _queue_finish(
        self, tab_id: str, transfer_id: str, state: str, detail: str = ""
    ) -> None:
        if state == "failed" and tab_id in self._sftp_tabs and any(
                said in detail for said in (LOGIN_NEEDED, LOGIN_REFUSED)):
            _spawn(self._ask_login(self._sftp_tabs[tab_id]["session_id"]), "own login")
        row = js.document.getElementById(f"{tab_id}-{transfer_id}")
        if row:
            row.dataset.state = state
            if detail:
                row.title = detail        # long errors stay readable on hover
        entry = self._queue_bars.get((tab_id, transfer_id))
        if entry is None:
            return
        bar = entry["bar"]
        bar.set_state(self._BAR_STATES.get(state, "active"))
        bar.set_indeterminate(False)
        if state == "done":
            bar.set_value(1, 1, text=detail or state)
        else:
            # Keep the bar where it stopped; only the readout changes.
            bar.set_value(entry["seen"], entry["total"] or 1, text=detail or state)

    def _queue_pause(self, tab_id: str, transfer_id: str, detail: str) -> None:
        """
        A download that ran out of automatic retries. Its bytes so far are
        kept (in the browser's swap file, not under the real name) and a
        Resume button asks the server for the rest.
        """
        self._paused_transfers.add(transfer_id)
        self._queue_finish(tab_id, transfer_id, "paused", "paused")
        row = js.document.getElementById(f"{tab_id}-{transfer_id}")
        if row and detail:
            row.title = detail
        if row and not row.querySelector(".ix-queue-resume"):
            button = js.document.createElement("button")
            button.type = "button"
            button.className = "ix-queue-resume"
            button.title = "Carry on from where it stopped"
            button.innerHTML = '<span class="mdi mdi-play"></span>'
            button.addEventListener(
                "click",
                create_proxy(lambda _e: _spawn(self._resume_download(tab_id, transfer_id), "resume")),
            )
            row.insertBefore(button, row.querySelector(".ix-queue-cancel"))

    async def _resume_download(self, tab_id: str, transfer_id: str) -> None:
        if transfer_id not in self._paused_transfers:
            return
        self._paused_transfers.discard(transfer_id)
        row = js.document.getElementById(f"{tab_id}-{transfer_id}")
        if row:
            row.removeAttribute("data-state")
            resume = row.querySelector(".ix-queue-resume")
            if resume:
                resume.remove()
        entry = self._queue_bars.get((tab_id, transfer_id))
        if entry is not None:
            entry["bar"].set_state("active")
            entry["bar"].set_value(entry["seen"], entry["total"] or 1, text="resuming…")
        outcome = await filetransfer.resume(transfer_id, self._queue_progress(tab_id, transfer_id))
        if outcome.ok:
            self._queue_finish(tab_id, transfer_id, "done", _recovered(outcome))
        elif outcome.resumable:
            self._queue_pause(tab_id, transfer_id, outcome.error)
        elif outcome.cancelled:
            self._queue_finish(tab_id, transfer_id, "cancelled")
        else:
            self._queue_finish(tab_id, transfer_id, "failed", outcome.error)

    def _cancel_transfer(self, tab_id: str, transfer_id: str) -> None:
        """The row's ×: stops a running transfer, or discards a paused one."""
        filetransfer.cancel(transfer_id)
        if transfer_id in self._paused_transfers:
            self._paused_transfers.discard(transfer_id)
            row = js.document.getElementById(f"{tab_id}-{transfer_id}")
            resume = row.querySelector(".ix-queue-resume") if row else None
            if resume:
                resume.remove()
            self._queue_finish(tab_id, transfer_id, "cancelled")

    def _queue_note(self, tab_id: str, transfer_id: str, text: str) -> None:
        """Show a status in a row's readout without moving its bar."""
        entry = self._queue_bars.get((tab_id, transfer_id))
        if entry is not None:
            entry["bar"].set_value(entry["seen"], entry["total"] or 1, text=text)

    def _queue_release(self, tab_id: str, transfer_id: str) -> None:
        entry = self._queue_bars.pop((tab_id, transfer_id), None)
        if entry is not None:
            entry["bar"].destroy()

    def _queue_clear_finished(self, tab_id: str) -> None:
        rows = js.document.getElementById(f"queue-rows-{tab_id}")
        holder = js.document.getElementById(f"queue-{tab_id}")
        if not rows:
            return
        for row in list(rows.children):
            if row.dataset.state:
                self._queue_release(tab_id, str(row.id)[len(tab_id) + 1:])
                row.remove()
        if holder and rows.children.length == 0:
            holder.hidden = True

    async def _sftp_delete(self, tab_id: str, paths: list) -> None:
        entry = self._sftp_tabs.get(tab_id)
        if entry is None:
            return
        count = len(paths)
        label = paths[0].rsplit("/", 1)[-1] if count == 1 else f"{count} items"
        if not await message.confirm(
            f"Delete {label}?\n\nThis cannot be undone.",
            title="Delete", ok_text="Delete", danger=True,
        ):
            return
        result = await SFTPService().delete_async(entry["session_id"], paths)
        if result.get("failed"):
            self._toast(f"{len(result['failed'])} item(s) could not be deleted.", kind="error")
        await self._sftp_navigate(tab_id, entry["path"])

    def _sftp_rename(self, tab_id: str, path: str) -> None:
        entry = self._sftp_tabs.get(tab_id)
        if entry is None:
            return
        current = path.rsplit("/", 1)[-1]

        async def _run() -> None:
            new_name = await message.prompt(
                f"New name for “{current}”", title="Rename", value=current, ok_text="Rename"
            )
            if not new_name or new_name == current:  # cancelled, empty or unchanged
                return
            result = await SFTPService().rename_async(
                entry["session_id"], path, new_name
            )
            if not result.get("ok"):
                self._toast(result.get("error", "Rename failed"), kind="error")
            await self._sftp_navigate(tab_id, entry["path"])

        _spawn(_run(), "sftp rename")

    # ------------------------------------------------------------------
    # Session editor
    # ------------------------------------------------------------------

    async def _session_editor(self, session_id: int | None) -> None:
        existing: dict = {}
        if session_id:
            existing = await SessionService().get_async(session_id)
            if not existing:
                self._toast("Session not found.", kind="error")
                return

        modal = ModalWindow(
            ModalConfig(
                title="Edit session" if session_id else "New session",
                width=560,
                # What the fields plus the action row actually measure.
                # At 640 the Save button sat below the fold; short screens
                # still clamp to max-height and scroll.
                height=890,
            )
        )

        rdp = existing.get("options") if existing.get("type") == "rdp" else {}
        rdp = rdp if isinstance(rdp, dict) else {}
        has_password = existing.get("has_password")
        has_key = existing.get("has_private_key")
        has_passphrase = existing.get("has_passphrase")
        secret_help = (
            "Leave blank to keep the stored value."
            if (has_password or has_key)
            else None
        )

        form = Form(
            FormConfig(
                columns=2,
                submit_text="Save",
                cancel_text="Cancel",
                fields=[
                    FieldConfig(id="name", label="Name", required=True,
                                value=existing.get("name", ""), span=2),
                    FieldConfig(id="folder", label="Folder",
                                value=existing.get("folder", ""),
                                placeholder="Ungrouped"),
                    FieldConfig(id="session_type", label="Type", type="select",
                                value=existing.get("type", "ssh"),
                                # RDP only where the server has guacd (#55).
                                options=[SelectOption(key, caps["label"])
                                         for key, caps in SESSION_TYPES.items()
                                         if key != "rdp" or self._features.get("rdp")
                                         or existing.get("type") == "rdp"]),
                    FieldConfig(id="host", label="Host", required=True,
                                value=existing.get("host", "")),
                    FieldConfig(id="port", label="Port", type="number",
                                value=existing.get("port", 22), min=1, max=65535),
                    FieldConfig(id="username", label="Username",
                                value=existing.get("username", ""), span=2,
                                autocomplete="off",
                                help="For RDP: user, DOMAIN\\user or user@domain."
                                if existing.get("type") == "rdp" else None),
                    FieldConfig(id="password", label="Password", type="password",
                                span=2, autocomplete="new-password",
                                help=secret_help,
                                placeholder="••••••" if has_password else ""),
                    FieldConfig(id="private_key", label="Private key (PEM)",
                                type="textarea", rows=5, span=2,
                                # Not DSA: paramiko 5 dropped DSSKey, and
                                # ssh.py builds its loader list from what the
                                # installed paramiko actually exposes.
                                help="RSA, Ed25519 or ECDSA."
                                     + (" Stored key in place." if has_key else ""),
                                placeholder="-----BEGIN OPENSSH PRIVATE KEY-----"
                                            if not has_key else "Stored — leave blank to keep"),
                    FieldConfig(id="passphrase", label="Key passphrase", type="password",
                                span=2, autocomplete="new-password",
                                help="Only for an encrypted key. A new key replaces "
                                     "the stored passphrase."
                                     + (" Leave blank to keep the stored one."
                                        if has_passphrase else ""),
                                placeholder="••••••" if has_passphrase else ""),
                    FieldConfig(id="via_session_id", label="Connect", type="select",
                                span=2, value=str(existing.get("via_session_id") or 0),
                                help="For VNC and RDP. A tunnel reaches a desktop that "
                                     "only listens on its own machine (or network); give "
                                     "Host as seen from there.",
                                options=[SelectOption("0", "Directly")] + [
                                    SelectOption(str(s["id"]), f"Through SSH session “{s['name']}”")
                                    for s in self._sessions
                                    if session_caps(s.get("type")).get("tunnel")
                                    and not s.get("shared")
                                    and s["id"] != session_id
                                ]),
                    FieldConfig(id="own_login", label="Each person logs in themselves",
                                type="checkbox", value=bool(existing.get("own_login")), span=2,
                                help="People you share this site with are asked for their own "
                                     "login. The one above is only used for you."),
                    # RDP settings (#56), stored in the site's options.
                    FieldConfig(id="domain", label="Domain",
                                value=rdp.get("domain", ""), placeholder="Optional",
                                help="Or put it in the username: DOMAIN\\user."),
                    FieldConfig(id="security", label="Security", type="select",
                                value=rdp.get("security", "any"),
                                options=[SelectOption(k, v) for k, v in RDP_SECURITY],
                                help="Negotiate suits most servers. RDP security is "
                                     "legacy: weak, and no certificate to pin."),
                    FieldConfig(id="resize", label="When the pane resizes", type="select",
                                value=rdp.get("resize", "display-update"),
                                options=[SelectOption(k, v) for k, v in RDP_RESIZE]),
                    FieldConfig(id="keyboard", label="Keyboard layout", type="select",
                                value=rdp.get("keyboard", "en-us-qwerty"),
                                options=[SelectOption(k, v) for k, v in RDP_KEYBOARDS],
                                help="The layout the Windows session uses."),
                    FieldConfig(id="console", label="Admin console session", type="checkbox",
                                value=bool(rdp.get("console")), span=2),
                    FieldConfig(id="audio", label="Play the desktop's sound", type="checkbox",
                                value=bool(rdp.get("audio", True)), span=2,
                                help="Off saves bandwidth on slow links. Each pane "
                                     "also has a Mute button."),
                    # Performance (#74). Custom shows the colour depth and effects.
                    FieldConfig(id="performance", label="Performance", type="select",
                                value=rdp.get("performance", "balanced"),
                                options=[SelectOption(k, v) for k, v in RDP_PERFORMANCE],
                                help="Best quality turns on every Windows effect; Slow "
                                     "link uses 16-bit colour and turns them all off."),
                    FieldConfig(id="color_depth", label="Colour depth", type="select",
                                value=str(rdp.get("color_depth", "")),
                                options=[SelectOption(k, v) for k, v in RDP_COLOR_DEPTHS]),
                    *[FieldConfig(id=key, label=label, type="checkbox",
                                  value=bool(rdp.get(key, RDP_PRESETS["balanced"][key])))
                      for key, _param, label in RDP_EFFECTS],
                    FieldConfig(id="hidpi", label="Use every pixel on high-DPI screens",
                                type="checkbox", value=bool(rdp.get("hidpi", False)), span=2,
                                help="Sharper, but Windows draws everything smaller (half "
                                     "size on a 2x screen). Raise the display scaling inside "
                                     "Windows to make it bigger again. Off: normal size, a "
                                     "little soft."),
                    # Remote Desktop Gateway (#75). Empty host: none.
                    FieldConfig(id="gateway_host", label="Remote Desktop Gateway",
                                value=rdp.get("gateway_host", ""), placeholder="None",
                                help="For a desktop behind a gateway, e.g. rdgw.example.com. "
                                     "Host above is then the desktop as the gateway sees it."),
                    FieldConfig(id="gateway_port", label="Gateway port", type="number",
                                value=rdp.get("gateway_port", 443), min=1, max=65535),
                    FieldConfig(id="gateway_same_login", label="Gateway uses the same login",
                                type="checkbox", span=2,
                                value=bool(rdp.get("gateway_same_login", True))),
                    FieldConfig(id="gateway_username", label="Gateway username",
                                value=rdp.get("gateway_username", ""), autocomplete="off",
                                help="user, DOMAIN\\user or user@domain."),
                    FieldConfig(id="gateway_domain", label="Gateway domain",
                                value=rdp.get("gateway_domain", ""), placeholder="Optional"),
                    FieldConfig(id="gateway_password", label="Gateway password",
                                type="password", span=2, autocomplete="new-password",
                                help="Leave blank to keep the stored value."
                                if existing.get("has_gateway_password") else None,
                                placeholder="••••••" if existing.get("has_gateway_password")
                                else ""),
                    # The shared drive (#76), where the server has drives.
                    FieldConfig(id="drive", label="Shared drive in Windows", type="checkbox",
                                value=bool(rdp.get("drive", False)), span=2,
                                help="Windows sees an \u201cIguanaXterm\u201d drive; the pane's "
                                     "Files tab shows the same folder here. Each person gets "
                                     "their own."),
                    FieldConfig(id="drive_upload", label="Files can go to Windows",
                                type="checkbox", value=bool(rdp.get("drive_upload", True))),
                    FieldConfig(id="drive_download", label="Files can come from Windows",
                                type="checkbox", value=bool(rdp.get("drive_download", True))),
                    FieldConfig(id="printing", label="Print to PDF", type="checkbox",
                                value=bool(rdp.get("printing", False)), span=2,
                                help="Windows gets an \u201cIguanaXterm PDF\u201d printer; "
                                     "whatever you print there downloads here as a PDF."),
                    FieldConfig(id="desktop_thumbprint", label="Desktop certificate thumbprint",
                                value=rdp.get("desktop_thumbprint", ""), span=2,
                                placeholder="Optional",
                                help="Behind a gateway IguanaXterm can't check the desktop's "
                                     "certificate itself. Paste its Thumbprint (Windows: "
                                     "certificate → Details) to have it checked; without it, "
                                     "only the gateway's certificate is."),
                    FieldConfig(id="description", label="Description",
                                value=existing.get("description", ""), span=2),
                ],
            ),
            container=modal.body,
        )

        def _on_type_change(payload: dict) -> None:
            if payload.get("id") == "performance":
                _apply_performance("rdp", payload.get("value"))
                return
            if payload.get("id") == "gateway_same_login":
                _apply_gateway("rdp", payload.get("value"))
                return
            if payload.get("id") == "drive":
                _apply_drive("rdp", payload.get("value"))
                return
            if payload.get("id") != "session_type":
                return
            # Each type has its own default port. Telnet has no user or key
            # auth, FTP has a user and password but no key, and VNC has only a
            # password -- plus the choice of tunnel, which nothing else uses.
            session_type = payload.get("value") or "ssh"
            form.set_values({"port": session_caps(session_type)["port"]})
            _apply_type(session_type)

        def _apply_type(session_type: str) -> None:
            for field in ("password",):
                form.set_field_disabled(field, session_type == "telnet")
            form.set_field_disabled("username", session_type in ("telnet", "vnc"))
            form.set_field_disabled("private_key", session_type in ("telnet", "ftp", "vnc", "rdp"))
            form.set_field_disabled("passphrase", session_type in ("telnet", "ftp", "vnc", "rdp"))
            if own_login_fields(session_type):
                form.show_field("own_login")
            else:
                form.hide_field("own_login")
            form.set_field_disabled("via_session_id", not session_caps(session_type)["desktop"])
            for field in _RDP_FIELDS:
                if session_type == "rdp":
                    form.show_field(field)
                else:
                    form.hide_field(field)
            current = form.get_values()
            _apply_performance(session_type, current.get("performance"))
            _apply_gateway(session_type, current.get("gateway_same_login"))
            _apply_drive(session_type, current.get("drive"))

        def _apply_drive(session_type: str, on) -> None:
            """The drive's switches only when it's on, and only if drives exist (#76)."""
            offered = session_type == "rdp" and bool(self._features.get("rdp_drive"))
            for field, show in (("drive", offered), ("drive_upload", offered and on),
                                ("drive_download", offered and on)):
                if show:
                    form.show_field(field)
                else:
                    form.hide_field(field)

        def _apply_gateway(session_type: str, same_login) -> None:
            """The gateway's own login only when it differs (#75)."""
            own = session_type == "rdp" and not same_login
            for field in _RDP_GATEWAY_LOGIN_FIELDS:
                if own:
                    form.show_field(field)
                else:
                    form.hide_field(field)

        def _apply_performance(session_type: str, performance) -> None:
            """Colour depth and the effects show only for Custom (#74)."""
            custom = session_type == "rdp" and performance == "custom"
            for field in _RDP_CUSTOM_FIELDS:
                if custom:
                    form.show_field(field)
                else:
                    form.hide_field(field)

        form.on_change(_on_type_change)
        # An existing profile opens with its own type's fields, not SSH's.
        _apply_type(existing.get("type", "ssh"))
        form.on_cancel(lambda _payload: modal.hide())

        def _on_submit(values: dict) -> None:
            _spawn(_save(values), "session save")

        async def _save(values: dict) -> None:
            form.set_busy(True)
            try:
                payload = {
                    "session_id": session_id,
                    "name": values.get("name", ""),
                    "host": values.get("host", ""),
                    "port": int(values.get("port") or 22),
                    "username": values.get("username") or "",
                    "session_type": values.get("session_type", "ssh"),
                    "folder": values.get("folder") or "",
                    "description": values.get("description") or "",
                    "via_session_id": int(values.get("via_session_id") or 0),
                    "own_login": bool(values.get("own_login")),
                }
                if payload["session_type"] == "rdp":
                    payload["options"] = {
                        "domain": values.get("domain") or "",
                        "security": values.get("security") or "any",
                        "resize": values.get("resize") or "display-update",
                        "keyboard": values.get("keyboard") or "en-us-qwerty",
                        "console": bool(values.get("console")),
                        "audio": bool(values.get("audio")),
                        "performance": values.get("performance") or "balanced",
                        "color_depth": values.get("color_depth") or "",
                        **{key: bool(values.get(key)) for key, _param, _label in RDP_EFFECTS},
                        "hidpi": bool(values.get("hidpi")),
                        "gateway_host": (values.get("gateway_host") or "").strip(),
                        "gateway_port": int(values.get("gateway_port") or 443),
                        "gateway_same_login": bool(values.get("gateway_same_login")),
                        "gateway_username": values.get("gateway_username") or "",
                        "gateway_domain": values.get("gateway_domain") or "",
                        "desktop_thumbprint": values.get("desktop_thumbprint") or "",
                        "drive": bool(values.get("drive")),
                        "drive_upload": bool(values.get("drive_upload")),
                        "drive_download": bool(values.get("drive_download")),
                        "printing": bool(values.get("printing")),
                    }
                    # Three-state like the site password: blank keeps it.
                    if values.get("gateway_password"):
                        payload["gateway_password"] = values["gateway_password"]
                    elif not existing.get("has_gateway_password"):
                        payload["gateway_password"] = ""
                # An empty secret field means "unchanged" when one is stored,
                # and the service's sentinel default expresses that by omission.
                if values.get("password"):
                    payload["password"] = values["password"]
                elif not has_password:
                    payload["password"] = ""
                if values.get("private_key"):
                    payload["private_key"] = values["private_key"]
                elif not has_key:
                    payload["private_key"] = ""
                # Omitted keeps the stored passphrase; the service drops it
                # when the key is replaced and no new passphrase comes along.
                if values.get("passphrase"):
                    payload["passphrase"] = values["passphrase"]
                elif not has_passphrase:
                    payload["passphrase"] = ""

                result = await SessionService().save_async(**payload)
                if not result.get("ok"):
                    if result.get("errors"):
                        form.set_errors(result["errors"])
                    else:
                        form.set_error(None, result.get("error", "Could not save"))
                    return
                modal.hide()
                await self._reload_sessions()
            finally:
                form.set_busy(False)

        form.on_submit(_on_submit)
        modal.show()
        form.focus_first()

    async def _confirm_delete(self, session_id: int) -> None:
        session = self._session(session_id)
        if session is None:
            return
        if not await message.confirm(
            f"Delete session “{session['name']}”?",
            title="Delete session", ok_text="Delete", danger=True,
        ):
            return
        result = await SessionService().delete_async(session_id)
        if not result.get("ok"):
            self._toast(result.get("error", "Could not delete"), kind="error")
            return
        self._selected_id = None
        await self._reload_sessions()

    async def _forget_host_key(self, session_id: int) -> None:
        result = await SessionService().clear_host_key_async(session_id)
        if not result.get("ok"):
            self._toast(result.get("error", "Could not clear the host key"), kind="error")
            return
        self._toast("Host key cleared; it will be re-pinned on next connect.", kind="success")
        await self._reload_sessions()

    # ------------------------------------------------------------------
    # Account dialogs
    # ------------------------------------------------------------------

    async def _assign_lists_dialog(self, user_id: int, username: str) -> None:
        """Which of my site lists one account has, from the Users screen (#40)."""
        current = await SiteListService().lists_for_async(user_id)
        if not current.get("ok"):
            self._toast(current.get("error", "User not found"), kind="error")
            return
        if not current["lists"]:
            self._toast("Make a site list first (Site lists in the toolbar).", kind="warning")
            return
        done: asyncio.Future = asyncio.get_running_loop().create_future()
        modal = ModalWindow(ModalConfig(title=f"Site lists for {username}", width=460, height=420))
        form = Form(
            FormConfig(
                submit_text="Save",
                fields=[FieldConfig(
                    id="lists", label="Assigned", type="checkbox_group",
                    value=[str(i) for i in current["assigned"]],
                    options=[SelectOption(str(item["id"]), item["name"]) for item in current["lists"]],
                )],
            ),
            container=modal.body,
        )

        async def _save(values: dict) -> None:
            form.set_busy(True)
            try:
                chosen = [int(v) for v in (values.get("lists") or [])]
                result = await SiteListService().assign_async(user_id, chosen)
                if not result.get("ok"):
                    form.set_error(None, result.get("error", "Failed"))
                    return
                modal.hide()
                if not done.done():
                    done.set_result(True)
            finally:
                form.set_busy(False)

        form.on_submit(lambda values: _spawn(_save(values), "assign lists"))
        modal.on_hide(lambda *_: done.done() or done.set_result(False))
        modal.show()
        await done

    async def _lists_panel(self) -> None:
        """Site lists (#40): build lists of sites and assign them to people."""
        my_role = self._me.get("role")
        if my_role not in ("admin", "power"):
            self._toast("Only Admins and Power Users manage site lists.", kind="warning")
            return
        is_admin = my_role == "admin"

        modal = ModalWindow(ModalConfig(title="Site lists", width=820, height=560))
        modal.body.innerHTML = (
            f'<div class="ix-admin">'
            f'  <div class="ix-admin-table" id="ix-lists-table"></div>'
            f'  <div class="ix-admin-form" id="ix-lists-form"></div>'
            "</div>"
        )
        columns = [ColumnConfig(id="name", header="Name")]
        if is_admin:
            columns.append(ColumnConfig(id="owner", header="Owner", width=110))
        columns += [
            ColumnConfig(id="site_count", header="Sites", width=70, align="right"),
            ColumnConfig(id="member_count", header="People", width=80, align="right"),
            ColumnConfig(id="files_label", header="Files", width=70),
        ]
        table = DataTable(
            DataTableConfig(
                columns=columns,
                selection="single",
                empty_text="No site lists yet. Name one below to start.",
                context_actions=[
                    TableAction("edit", "Edit…", "mdi-pencil"),
                    TableAction(separator=True),
                    TableAction("delete", "Delete list", "mdi-delete", danger=True),
                ],
            ),
            container=modal.body.querySelector("#ix-lists-table"),
        )

        async def _refresh() -> None:
            rows = await SiteListService().list_async()
            table.set_rows([
                {**row, "files_label": "Allowed" if row.get("allow_files") else "—"}
                for row in rows
            ])

        def _on_action(payload: dict) -> None:
            list_id = int(payload.get("id"))
            action = payload.get("action")

            async def _run() -> None:
                if action == "edit":
                    await self._list_editor(list_id)
                elif action == "delete":
                    preview = await SiteListService().delete_preview_async(list_id)
                    if not preview.get("ok"):
                        self._toast(preview.get("error", "List not found"), kind="error")
                        return
                    people = preview.get("members") or 0
                    text = f"Delete the site list “{preview.get('name')}”?"
                    if people:
                        text += (f" {people} {'person loses' if people == 1 else 'people lose'}"
                                 " access to its sites, and anything they have open closes.")
                    if not await message.confirm(text, title="Delete site list",
                                                 ok_text="Delete", danger=True):
                        return
                    result = await SiteListService().delete_async(list_id)
                    if not result.get("ok"):
                        self._toast(result.get("error", "Could not delete"), kind="error")
                await _refresh()

            _spawn(_run(), f"site list {action}")

        table.on_action(_on_action)
        table.on_activate(lambda payload: _on_action({**payload, "action": "edit"}))

        create_form = Form(
            FormConfig(
                columns=2,
                submit_text="New list",
                fields=[FieldConfig(id="name", label="New site list", required=True,
                                    placeholder="Lab servers")],
            ),
            container=modal.body.querySelector("#ix-lists-form"),
        )

        async def _create(values: dict) -> None:
            create_form.set_busy(True)
            try:
                result = await SiteListService().save_async(name=values.get("name", ""))
                if not result.get("ok"):
                    if result.get("errors"):
                        create_form.set_errors(result["errors"])
                    else:
                        create_form.set_error(None, result.get("error", "Failed"))
                    return
                create_form.set_values({"name": ""})
                await _refresh()
            finally:
                create_form.set_busy(False)
            # Straight into choosing its sites and people.
            await self._list_editor(int(result["id"]))
            await _refresh()

        create_form.on_submit(lambda values: _spawn(_create(values), "create site list"))
        modal.show()
        await _refresh()

    async def _list_editor(self, list_id: int) -> None:
        """One list: its name, the file switch, its sites and its people."""
        current, candidates = await asyncio.gather(
            SiteListService().get_async(list_id), SiteListService().candidates_async()
        )
        if not current.get("ok"):
            self._toast(current.get("error", "List not found"), kind="error")
            return
        is_admin = self._me.get("role") == "admin"

        def _site_label(site: dict) -> str:
            where = site.get("folder") or UNSORTED
            label = f"{where} / {site['name']}"
            if is_admin and site.get("user_id") != self._me.get("user_id"):
                label += f"  ({site.get('owner', '')})"
            return label

        sites = {site["id"]: site for site in candidates.get("sites", [])}
        # A site already in the list stays offered even if this person
        # couldn't add it now (an Admin's site in a list they now own).
        for site in current.get("sites", []):
            sites.setdefault(site["id"], site)
        members = {member["id"]: member for member in candidates.get("members", [])}
        for member in current.get("members", []):
            members.setdefault(member["id"], member)

        done: asyncio.Future = asyncio.get_running_loop().create_future()
        modal = ModalWindow(ModalConfig(title=f"Site list: {current['name']}", width=640, height=640))
        form = Form(
            FormConfig(
                columns=2,
                submit_text="Save",
                fields=[
                    FieldConfig(id="name", label="Name", required=True, value=current["name"]),
                    FieldConfig(id="allow_files", label="Allow file browser", type="toggle",
                                value=current["allow_files"],
                                help="Off: people get the terminal or desktop only."),
                    FieldConfig(id="description", label="Description", type="textarea", span=2,
                                value=current.get("description", "")),
                    FieldConfig(
                        id="sites", label="Sites", type="checkbox_group", span=2,
                        value=[str(site["id"]) for site in current.get("sites", [])],
                        options=[SelectOption(str(sid), _site_label(site))
                                 for sid, site in sites.items()],
                        help="" if sites else "You have no saved sites to add yet.",
                    ),
                    FieldConfig(
                        id="members", label="Assigned to", type="checkbox_group", span=2,
                        value=[str(member["id"]) for member in current.get("members", [])],
                        options=[
                            SelectOption(
                                str(mid),
                                member["username"] if member.get("role") == "user"
                                else f"{member['username']} ({_ROLE_LABELS.get(member.get('role'), '')})",
                            )
                            for mid, member in members.items()
                        ],
                        help="" if members else "Create a User first (Users in the toolbar).",
                    ),
                ],
            ),
            container=modal.body,
        )

        async def _save(values: dict) -> None:
            form.set_busy(True)
            try:
                service = SiteListService()
                result = await service.save_async(
                    list_id=list_id, name=values.get("name", ""),
                    description=values.get("description", ""),
                    allow_files=bool(values.get("allow_files")),
                )
                if result.get("ok"):
                    result = await service.set_items_async(
                        list_id, [int(v) for v in (values.get("sites") or [])]
                    )
                if result.get("ok"):
                    result = await service.set_members_async(
                        list_id, [int(v) for v in (values.get("members") or [])]
                    )
                if not result.get("ok"):
                    if result.get("errors"):
                        form.set_errors(result["errors"])
                    else:
                        form.set_error(None, result.get("error", "Failed"))
                    return
                modal.hide()
                self._toast("Site list saved.", kind="success")
                if not done.done():
                    done.set_result(True)
            finally:
                form.set_busy(False)

        form.on_submit(lambda values: _spawn(_save(values), "save site list"))
        modal.on_hide(lambda *_: done.done() or done.set_result(False))
        modal.show()
        await done

    def _password_dialog(self) -> None:
        modal = ModalWindow(ModalConfig(title="Change password", width=440, height=360))
        form = Form(
            FormConfig(
                submit_text="Change password",
                cancel_text="Cancel",
                fields=[
                    FieldConfig(id="current_password", label="Current password",
                                type="password", required=True,
                                autocomplete="current-password"),
                    FieldConfig(id="new_password", label="New password",
                                type="password", required=True, min_length=8,
                                autocomplete="new-password"),
                    FieldConfig(id="confirm", label="Confirm new password",
                                type="password", required=True,
                                matches="new_password",
                                matches_message="Passwords do not match",
                                autocomplete="new-password"),
                ],
            ),
            container=modal.body,
        )
        form.on_cancel(lambda _payload: modal.hide())

        async def _submit(values: dict) -> None:
            form.set_busy(True)
            try:
                result = await UserService().change_own_password_async(
                    values["current_password"], values["new_password"]
                )
                if not result.get("ok"):
                    if result.get("errors"):
                        form.set_errors(result["errors"])
                    else:
                        form.set_error(None, result.get("error", "Could not change"))
                    return
                modal.hide()
                self._me["must_change_password"] = False
                self._toast("Password changed.", kind="success")
            finally:
                form.set_busy(False)

        form.on_submit(lambda values: _spawn(_submit(values), "password change"))
        modal.show()
        form.focus_first()

    async def _notice_dialog(self) -> None:
        """Post, change or clear the notice everyone sees (#104). Admins only."""
        state = await NoticeService().get_async()
        if not state.get("ok"):
            self._toast(state.get("error", "Could not load the notice."), kind="error")
            return
        notice = state.get("notice") or {}
        closes = self._restart_closes(state)

        modal = ModalWindow(ModalConfig(dispose_on_close=True, title="Notice", width=480, height=400))
        form = Form(
            FormConfig(
                submit_text="Update notice" if notice else "Post notice",
                cancel_text="Clear notice" if notice else "Cancel",
                fields=[
                    FieldConfig(id="at", label="Restart at (optional)", type="datetime-local",
                                value=self._local_datetime(notice.get("at")),
                                help="Everyone sees it in their own time zone. The notice goes "
                                     "away after the restart."),
                    FieldConfig(id="message", label="Message", type="textarea", rows=3,
                                max_length=300, value=notice.get("message", ""),
                                placeholder="Updating to a new version, back in five minutes.",
                                help=closes),
                ],
            ),
            container=modal.body,
        )

        async def _submit(values: dict) -> None:
            form.set_busy(True)
            try:
                at = values.get("at")
                # Half filled in, it reads as empty, which would post no time.
                picker = modal.body.querySelector('input[type="datetime-local"]')
                if picker and picker.validity.badInput:
                    form.set_errors({"at": "Give both a date and a time, or neither."})
                    return
                # The browser reads a time without an offset as local time.
                seconds = int(js.Date.new(at).getTime() // 1000) if at else 0
                result = await NoticeService().post_async(values.get("message") or "", seconds)
                if not result.get("ok"):
                    if result.get("errors"):
                        form.set_errors(result["errors"])
                    else:
                        form.set_error(None, result.get("error", "Could not post the notice."))
                    return
                modal.close()
                self._toast("Everyone signed in will see the notice.", kind="success")
            finally:
                form.set_busy(False)

        async def _clear() -> None:
            if notice:
                result = await NoticeService().clear_async()
                if not result.get("ok"):
                    form.set_error(None, result.get("error", "Could not clear the notice."))
                    return
                self._toast("Notice cleared.", kind="success")
            modal.close()

        form.on_submit(lambda values: _spawn(_submit(values), "post notice"))
        form.on_cancel(lambda _payload: _spawn(_clear(), "clear notice"))
        modal.show()
        form.focus_first()

    @staticmethod
    def _restart_closes(state: dict) -> str:
        """What a restart would end, from ``live.summary()``'s counts."""
        count, people = int(state["connections"]), int(state["people"])
        if not count:
            return "Nothing is open or transferring right now."
        plural = "s" if count != 1 else ""
        return (f"A restart now would end {count} connection{plural} or transfer{plural} "
                f"for {people} {'people' if people != 1 else 'person'}.")

    @staticmethod
    def _local_datetime(seconds) -> str | None:
        """A Unix time as a datetime-local value, in this browser's time zone."""
        if not seconds:
            return None
        at = js.Date.new(seconds * 1000)
        return (f"{at.getFullYear():04d}-{at.getMonth() + 1:02d}-{at.getDate():02d}"
                f"T{at.getHours():02d}:{at.getMinutes():02d}")

    async def _admin_panel(self) -> None:
        my_role = self._me.get("role")
        if my_role not in ("admin", "power"):
            self._toast("Only Admins and Power Users manage accounts.", kind="warning")
            return
        is_admin = my_role == "admin"

        modal = ModalWindow(ModalConfig(
            title="Users" if is_admin else "My Users", width=760, height=560,
        ))
        container = modal.body
        container.innerHTML = (
            f'<div class="ix-admin">'
            f'  <div class="ix-admin-table" id="ix-admin-table"></div>'
            f'  <div class="ix-admin-form" id="ix-admin-form"></div>'
            "</div>"
        )

        columns = [
            ColumnConfig(id="username", header="Username"),
            ColumnConfig(id="role_label", header="Role", width=110),
            ColumnConfig(id="lists_label", header="Site lists"),
            ColumnConfig(id="session_count", header="Sites", width=70, align="right"),
            ColumnConfig(id="created_at", header="Created", width=110),
        ]
        actions = []
        if is_admin:
            # Admins see who made each account; a Power User made them all.
            columns.insert(2, ColumnConfig(id="created_by_name", header="Created by", width=110))
            actions += [
                TableAction(f"role:{key}", f"Make {label}", icon)
                for key, label, icon in (
                    ("admin", _ROLE_LABELS["admin"], "mdi-shield-account"),
                    ("power", _ROLE_LABELS["power"], "mdi-account-cog"),
                    ("user", _ROLE_LABELS["user"], "mdi-account"),
                )
            ]
        actions += [
            TableAction("assign", "Assign site lists…", "mdi-format-list-checks"),
            TableAction("reset", "Reset password", "mdi-lock-reset"),
            TableAction(separator=True),
            TableAction("delete", "Delete user", "mdi-delete", danger=True),
        ]
        table = DataTable(
            DataTableConfig(
                columns=columns,
                selection="single",
                empty_text="No users" if is_admin else "You haven't created any Users yet",
                context_actions=actions,
            ),
            container=modal.body.querySelector("#ix-admin-table"),
        )

        async def _refresh() -> None:
            users = await UserService().list_async()
            table.set_rows([
                {
                    **user,
                    "role_label": _ROLE_LABELS.get(user.get("role"), user.get("role", "")),
                    "lists_label": ", ".join(user.get("lists") or []),
                }
                for user in users
            ])

        async def _confirm_delete(service, user_id: int, row: dict) -> bool:
            preview = await service.delete_preview_async(user_id)
            if not preview.get("ok"):
                self._toast(preview.get("error") or "User not found", kind="error")
                return False
            name = preview.get("username") or row.get("username")
            lines = [f"Delete “{name}”?"]
            sites = preview.get("sites") or 0
            if sites:
                lines.append(f"Their {sites} saved site{'s' if sites != 1 else ''} will be deleted.")
            users = preview.get("users") or 0
            if users:
                lines.append(
                    f"The {users} account{'s' if users != 1 else ''} they created "
                    f"will move to you."
                )
            return await message.confirm(
                " ".join(lines), title="Delete user", ok_text="Delete", danger=True,
            )

        def _on_action(payload: dict) -> None:
            user_id = payload.get("id")
            row = payload.get("row") or {}
            action = payload.get("action") or ""

            async def _run() -> None:
                service = UserService()
                if action == "delete":
                    if not await _confirm_delete(service, int(user_id), row):
                        return
                    result = await service.delete_async(int(user_id))
                elif action == "assign":
                    await self._assign_lists_dialog(int(user_id), row.get("username", ""))
                    await _refresh()
                    return
                elif action.startswith("role:"):
                    role = action.split(":", 1)[1]
                    if role == row.get("role"):
                        return
                    result = await service.set_role_async(int(user_id), role)
                elif action == "reset":
                    new_password = await message.prompt(
                        f"New password for {row.get('username')} (at least 8 characters)",
                        title="Reset password", ok_text="Reset", password=True,
                    )
                    if not new_password:  # cancelled or left empty
                        return
                    result = await service.reset_password_async(
                        int(user_id), new_password
                    )
                else:
                    return

                if not result.get("ok"):
                    self._toast(
                        result.get("error")
                        or "; ".join((result.get("errors") or {}).values())
                        or "Action failed",
                        kind="error",
                    )
                await _refresh()

            _spawn(_run(), f"admin {action}")

        table.on_action(_on_action)

        fields = [
            FieldConfig(id="username", label="New user", required=True),
            FieldConfig(id="password", label="Password", type="password",
                        required=True, min_length=8),
        ]
        if is_admin:
            fields.append(FieldConfig(
                id="role", label="Role", type="select", value="user",
                options=[SelectOption(key, _ROLE_LABELS[key]) for key in ("user", "power", "admin")],
            ))
        # Setting up a User is one step: create them with their lists (#40).
        my_lists = await SiteListService().list_async()
        if my_lists:
            fields.append(FieldConfig(
                id="lists", label="Assign site lists", type="checkbox_group", span=3,
                options=[SelectOption(str(item["id"]), item["name"]) for item in my_lists],
            ))
        create_form = Form(
            FormConfig(
                columns=3 if is_admin else 2,
                submit_text="Add user",
                fields=fields,
            ),
            container=modal.body.querySelector("#ix-admin-form"),
        )

        async def _create(values: dict) -> None:
            create_form.set_busy(True)
            try:
                result = await UserService().create_async(
                    values["username"], values["password"], values.get("role") or "user"
                )
                if not result.get("ok"):
                    if result.get("errors"):
                        create_form.set_errors(result["errors"])
                    else:
                        create_form.set_error(None, result.get("error", "Failed"))
                    return
                chosen = [int(value) for value in (values.get("lists") or [])]
                if chosen:
                    assigned = await SiteListService().assign_async(result["id"], chosen)
                    if not assigned.get("ok"):
                        self._toast(assigned.get("error", "Could not assign the lists"), kind="error")
                reset = {"username": "", "password": ""}
                if my_lists:
                    reset["lists"] = []
                create_form.set_values(reset)
                await _refresh()
            finally:
                create_form.set_busy(False)

        create_form.on_submit(lambda values: _spawn(_create(values), "create user"))

        modal.show()
        await _refresh()

    # ------------------------------------------------------------------
    # Feedback
    # ------------------------------------------------------------------

    def _toast(self, text: str, kind: str = "info") -> None:
        """A wapyt toast: info, success, warning or error."""
        message.toast(text, kind=kind)












# The session editor's RDP-only fields (#56), shown for RDP sites alone.
_RDP_FIELDS = ("domain", "security", "resize", "keyboard", "console", "audio",
               "performance", "hidpi", "gateway_host", "gateway_port", "gateway_same_login",
               "desktop_thumbprint", "printing")
# Shown only when the gateway's login differs from the desktop's (#75).
_RDP_GATEWAY_LOGIN_FIELDS = ("gateway_username", "gateway_domain", "gateway_password")
# Shown only when Performance is Custom (#74).
_RDP_CUSTOM_FIELDS = ("color_depth", *(key for key, _param, _label in RDP_EFFECTS))

# services/live.py REVOKED, which the relay sends when access is taken away.
_ACCESS_REMOVED = "Access to this site was removed."

# services/roles.py LABELS. Copied, not imported: that module is server-side.
_ROLE_LABELS = {"admin": "Admin", "power": "Power User", "user": "User"}


