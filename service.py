#!/usr/bin/env python3
"""
ASGI entrypoint for IguanaXterm.

    python service.py
    # or: uvicorn service:app --host 0.0.0.0 --port 8765

Everything server-side is wired here rather than inside the application module,
so ``appcode/iguanaxterm.py`` stays pure browser code. pytincture serves that
module's source to Pyodide; a server-only import sitting in it — even behind a
``sys.platform`` guard — is still visible to the AST pass that resolves the
widgetset and the entrypoint.
"""
from __future__ import annotations

import ipaddress
import math
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
APPCODE = HERE / "appcode"

# The BFF modules import each other as `services.<name>`, and pytincture loads
# them by path from the modules folder, so that folder has to be importable
# here too for the wiring below.
sys.path.insert(0, str(APPCODE))

def load_dotenv_file() -> None:
    """
    Load ``.env`` from the project root, if there is one.

    Compose reads it through `env_file`, but running `python service.py`
    directly did not — so the README's "copy .env.example to .env and edit"
    silently had no effect outside a container. Real environment variables
    always win, so an explicit `VAR=x python service.py` still overrides.
    """
    env_path = HERE / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


load_dotenv_file()


def register_mime_types() -> None:
    """
    Pin the types the browser is strict about. On Windows, ``mimetypes``
    reads the registry, where other software often maps ``.js`` to
    ``text/plain``; StaticFiles (xterm, noVNC's ES modules, GridStack) and
    pytincture's assets would then be served with a type the browser refuses.
    """
    import mimetypes

    for suffix, kind in (
        (".js", "text/javascript"), (".mjs", "text/javascript"), (".css", "text/css"),
        (".json", "application/json"), (".wasm", "application/wasm"),
        (".webp", "image/webp"), (".png", "image/png"), (".svg", "image/svg+xml"),
        (".zip", "application/zip"),
    ):
        mimetypes.add_type(kind, suffix)


register_mime_types()

from pytincture import PytinctureConfig, create_app  # noqa: E402
from pytincture.backend.middleware import RequestBodyLimitMiddleware  # noqa: E402

from services.db import init_db, session_secret  # noqa: E402
from services.login_page import LoginPageMiddleware, check_at_startup  # noqa: E402
from services.pool import sftp_pool, transfer_pool  # noqa: E402
from services.terminal_ws import router as terminal_router  # noqa: E402
from services.transfer import router as transfer_router  # noqa: E402
from services.downloads import router as downloads_router  # noqa: E402
from services.vnc_ws import router as vnc_router  # noqa: E402
from services.rdp_ws import router as rdp_router  # noqa: E402
from services.local_control import router as local_router, token as local_token  # noqa: E402
from services.notice import clear_after_restart, router as notice_router  # noqa: E402

APPLICATION = "iguanaxterm"
# IguanaXterm's own cookie names (iguanaxterm-dev-*, __Host-iguanaxterm-*),
# so another pytincture app on the host cannot sign this one out. Needs wapyt
# >= 10c24e8, whose filetransfer.js sends the CSRF header for a namespaced
# cookie. Change it here, in _CSRF_COOKIES and in
# tests/smoke/large_upload_smoke.py together; a change signs users out once.
COOKIE_NAMESPACE = "iguanaxterm"
PORT = int(os.getenv("PORT", "8765"))
# The address uvicorn listens on. With host networking (Linux) the container
# would otherwise publish plain HTTP to the whole network, so
# compose.host-network.yaml and podman-run.sh set 127.0.0.1.
BIND = os.getenv("GANXTERM_BIND", "0.0.0.0")


def canonical_origin() -> str:
    """
    The single origin this service is reached on.

    pytincture pins Origin and Fetch-Metadata checks to it, which is what makes
    a cross-site BFF call fail closed.
    """
    # The default is the literal IP, not "localhost": pytincture's loopback
    # check parses the host as an IP address, and a name never satisfies it.
    return os.getenv("GANXTERM_CANONICAL_ORIGIN", f"http://127.0.0.1:{PORT}").rstrip("/")


def _strip_port(value: str) -> str:
    """Drop a trailing :port, leaving IPv6 literals and bare names intact."""
    # A bare "[::1]" splits to tail="1]", which is not all digits, so the
    # bracketed form is safe without a special case.
    head, _, tail = value.rpartition(":")
    return head if head and tail.isdigit() else value


def allowed_hosts() -> tuple[str, ...]:
    """
    Exact Host values this service answers to.

    pytincture refuses to enable authentication without them — a wildcard Host
    is what makes DNS-rebinding attacks work. Behind a reverse proxy, set
    GANXTERM_ALLOWED_HOSTS to the public name.

    **Hostnames only, no ports.** Starlette's TrustedHostMiddleware compares
    against the Host header with the port stripped, and pytincture matches
    canonical_origin's bare hostname, so a "host:port" entry never matches
    anything. The canonical origin's hostname is always included, because
    pytincture rejects a configuration where it is missing — and the container
    case makes that easy to get wrong, since the published port differs from
    the one the app listens on inside.
    """
    configured = os.getenv("GANXTERM_ALLOWED_HOSTS", "").strip()
    if configured:
        hosts = [
            _strip_port(part.strip()) for part in configured.split(",") if part.strip()
        ]
    else:
        # IPv6 loopback is deliberately absent: pytincture's loopback check
        # wants the bracketed "[::1]" form while Starlette splits the Host
        # header on ":", and the two do not agree. Set GANXTERM_ALLOWED_HOSTS
        # if you genuinely need it.
        hosts = ["127.0.0.1"]

    canonical = urlsplit(canonical_origin()).hostname
    if canonical and canonical not in hosts:
        hosts.append(canonical)
    return tuple(dict.fromkeys(hosts))


def login_lifetime() -> tuple[int, int]:
    """
    ``(idle, absolute)`` seconds a login lasts: without a request, and at most.

    pytincture reads AUTH_SESSION_* only outside service mode, where
    PytinctureConfig's own defaults win, so these have to be passed to it.
    """
    def hours(name: str, default: float) -> float:
        raw = os.getenv(name, "").strip()
        try:
            value = float(raw) if raw else default
        except ValueError:
            value = math.nan
        # A minute to a year: NaN and infinity fail the comparison too.
        if not 1 / 60 <= value <= 8760:
            sys.exit(f"{name}={raw!r}: give a number of hours between 0.017 (a minute) and 8760 (a year)")
        return value

    idle = hours("GANXTERM_LOGIN_IDLE_HOURS", 8)
    most = hours("GANXTERM_LOGIN_MAX_HOURS", max(24, idle))
    if most < idle:
        sys.exit("GANXTERM_LOGIN_MAX_HOURS is shorter than GANXTERM_LOGIN_IDLE_HOURS")
    return math.ceil(idle * 3600), math.ceil(most * 3600)


def is_loopback_deployment(origin: str) -> bool:
    """True when this process is serving plain HTTP on localhost."""
    parsed = urlsplit(origin)
    if parsed.scheme == "https":
        return False
    try:
        return ipaddress.ip_address(parsed.hostname or "").is_loopback
    except ValueError:
        return False


# pytincture's own cap on every request body. Kept for everything but uploads.
_DEFAULT_BODY_LIMIT = 2 * 1024 * 1024

_UPLOAD_PATH = re.compile(r"/files/\d+/upload")


def max_upload_bytes() -> int:
    """Largest single file the upload route accepts. Default 64 GiB."""
    return int(os.getenv("GANXTERM_MAX_UPLOAD_BYTES", str(64 * 1024**3)))


class BodyLimitExceptUploads:
    """
    pytincture's 2 MiB body limit on every path except the upload route.

    pytincture applies one limit to the whole app, and at its default every
    photo over 2 MiB came back 413 before the upload route ever ran. So the
    app-wide limit is raised to the upload cap, and this puts the original
    back, outermost, on everything else: login, the BFF, the rest. It is
    pytincture's own middleware class, so the behaviour there is unchanged.

    The exempt route authenticates before reading a byte and streams what it
    reads straight to the remote (see ``transfer.upload``).
    """

    def __init__(self, app, max_bytes: int = _DEFAULT_BODY_LIMIT) -> None:
        self.app = app
        self.limited = RequestBodyLimitMiddleware(app, max_bytes)

    async def __call__(self, scope, receive, send) -> None:
        if (
            scope["type"] == "http"
            and scope.get("method") == "POST"
            and _UPLOAD_PATH.fullmatch(scope.get("path", ""))
        ):
            await self.app(scope, receive, send)
        else:
            await self.limited(scope, receive, send)


def build_app():
    init_db()

    # Both hooks are registered by dotted path rather than by calling
    # set_user_authenticator()/set_bff_policy_hook(). create_app() loads its own
    # isolated backend module, so a setter called against the shared
    # pytincture.backend.app never reaches it and startup fails with
    # "@bff_policy exports require BFF_POLICY_HOOK_PATH". The dotted form is
    # what the docs recommend for service mode, and it resolves per backend.
    #
    # AUTH_USER_AUTHENTICATOR is what points local login at our users table.
    # Without it pytincture falls back to the AUTH_PASSWORD_HASHES environment
    # variable and nobody can log in at all.
    hooks = {
        "AUTH_USER_AUTHENTICATOR": "services.auth.authenticate",
        "BFF_POLICY_HOOK_PATH": "services.auth.policy_hook",
        # Claims returned by the authenticator are dropped from the session
        # unless they are declared here: _build_auth_session_user() copies only
        # a fixed set plus whatever AUTH_SESSION_CLAIM_KEYS names. Without this
        # the BFF services see no user_id and every call is denied 403 — with
        # "BFF policy denied the operation" and nothing to say why.
        "AUTH_SESSION_CLAIM_KEYS": "user_id,role,is_admin,username",
    }

    origin = canonical_origin()
    # pytincture will not run authenticated over plain HTTP: production mode
    # demands an https canonical_origin and secure cookies. Loopback
    # development is the documented exception, and it is the only thing
    # enable_dev_email_login buys us here — pytincture's password-less loopback
    # branch is unreachable once set_user_authenticator() is installed, because
    # that path returns or raises before ever reaching it. Passwords are still
    # required in dev.
    loopback = is_loopback_deployment(origin)
    if loopback:
        print(
            "  Loopback development mode: plain HTTP on localhost.\n"
            "  Set GANXTERM_CANONICAL_ORIGIN to an https:// URL (and put TLS in\n"
            "  front) before exposing this to anything but your own machine.",
            flush=True,
        )

    idle_seconds, most_seconds = login_lifetime()
    application = create_app(
        PytinctureConfig(
            modules_path=str(APPCODE),
            default_application=APPLICATION,
            enable_user_login=True,
            enable_dev_email_login=loopback,
            # Session/CSRF cookie names: <ns>-dev-* over loopback HTTP,
            # __Host-<ns>-* over HTTPS. Changing it signs existing users out
            # once. _CSRF_COOKIES in appcode must match (a test checks).
            cookie_namespace=COOKIE_NAMESPACE,
            session_secret=session_secret(),
            session_max_age_seconds=idle_seconds,
            session_absolute_max_age_seconds=most_seconds,
            # Off here, but checked against the login's lifetime regardless.
            bff_replay_token_ttl_seconds=min(300, idle_seconds),
            allowed_hosts=allowed_hosts(),
            canonical_origin=origin,
            trusted_proxy_headers=not loopback,
            # The upload cap. Every other path is held to 2 MiB by
            # BodyLimitExceptUploads, wrapped around the app below.
            max_request_body_bytes=max(max_upload_bytes(), _DEFAULT_BODY_LIMIT),
            environment=hooks,
        )
    )

    # Relabel pytincture's hardcoded email login field; see login_page.py.
    check_at_startup()
    application.add_middleware(LoginPageMiddleware)

    application.include_router(terminal_router)
    application.include_router(transfer_router)
    application.include_router(downloads_router)
    application.include_router(vnc_router)
    application.include_router(rdp_router)
    application.include_router(notice_router)
    if local_token():   # only when a launcher on this computer started us
        application.include_router(local_router)

    # xterm is served from this origin because pytincture's CSP is
    # `script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:` and
    # `style-src 'self' 'unsafe-inline'` — a CDN is blocked outright. The
    # wapyt Terminal widget loads these four files from `assetBase`.
    from fastapi.staticfiles import StaticFiles

    application.mount(
        "/xterm", StaticFiles(directory=str(APPCODE / "vendor" / "xterm")), name="xterm"
    )

    # GridStack, vendored for the same CSP reason and loaded on demand the
    # first time the workspace is tiled. It lives here rather than in wapyt
    # because the widgetset's manifest loads every asset on every page, for
    # every app, and only this one tiles.
    application.mount(
        "/gridstack",
        StaticFiles(directory=str(APPCODE / "vendor" / "gridstack")),
        name="gridstack",
    )

    # noVNC, vendored unmodified (MPL-2.0; see its VERSION file), loaded as ES
    # modules the first time a desktop opens. Same-origin for the same CSP
    # reason as xterm.
    application.mount(
        "/novnc", StaticFiles(directory=str(APPCODE / "vendor" / "novnc")), name="novnc"
    )
    # guacamole-common-js 1.6.0, for RDP panes (#58); loaded on first use.
    application.mount(
        "/guacamole", StaticFiles(directory=str(APPCODE / "vendor" / "guacamole")),
        name="guacamole",
    )

    # Application artwork. Same-origin for the same CSP reason as xterm:
    # img-src allows https:, but keeping it local means the branding still
    # renders on an air-gapped deployment.
    application.mount(
        "/static", StaticFiles(directory=str(APPCODE / "static")), name="static"
    )

    # At startup, not here: importing this module is not a restart.
    application.on_event("startup")(clear_after_restart)

    @application.on_event("shutdown")
    async def _close_pool() -> None:
        sftp_pool.close_all()
        transfer_pool.close_all()

    return BodyLimitExceptUploads(application)


app = build_app()


class PipeSafeStream:
    """
    stdout/stderr that drops output instead of raising once nobody reads it.

    In a container stdout is a pipe to conmon. If conmon dies (systemd killed
    the unit that started it -- 2026-11-24, after a failed podman-restart.service)
    the container keeps running, but every write raises BrokenPipeError
    (Python ignores SIGPIPE). pytincture prints on each BFF call, so every
    classcall became a 500 while /healthz, which prints nothing, stayed 200:
    an empty sidebar with nothing in the log to say why. Losing log lines is
    better than failing requests.
    """

    def __init__(self, stream) -> None:
        self._stream = stream
        self.broken = False

    def write(self, data):
        if self.broken:
            return len(data)
        try:
            return self._stream.write(data)
        except (OSError, ValueError):
            # OSError: EPIPE (BrokenPipeError) on Linux, a plain EINVAL on
            # Windows. ValueError: the underlying file was closed.
            self.broken = True
            return len(data)

    def flush(self) -> None:
        if self.broken:
            return
        try:
            self._stream.flush()
        except (OSError, ValueError):
            self.broken = True

    def __getattr__(self, name):
        return getattr(self._stream, name)


def guard_std_streams() -> None:
    """Wrap sys.stdout/sys.stderr in PipeSafeStream (idempotent)."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is not None and not isinstance(stream, PipeSafeStream):
            setattr(sys, name, PipeSafeStream(stream))


if __name__ == "__main__":
    import uvicorn

    # Before uvicorn configures logging, so its handlers hold the guarded streams.
    guard_std_streams()

    print(
        f"""
  ___                               __  __
 |_ _|__ _ _  _  __ _ _ _  __ _   \\ \\/ /_ ______ _ __
  | |/ _` | || |/ _` | ' \\/ _` |   >  <  / -_) '_| '  \\
 |___\\__, |\\_,_|\\__,_|_||_\\__,_|  /_/\\_\\\\___|_| |_|_|_|
        |_|
  Browser-based SSH/Telnet Terminal Manager — pytincture/wapyt
  Developer : OldManGan <eliguana@protonmail.com>
  URL       : {canonical_origin()}/{APPLICATION}
""",
        flush=True,
    )
    uvicorn.run(app, host=BIND, port=PORT, log_level="info")
