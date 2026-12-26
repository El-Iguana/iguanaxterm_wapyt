"""
Path and formatting helpers shared by the browser UI and the server.

This module is imported on both sides. In the original app these were
reimplementations in JavaScript (``joinPath``, ``parentPath``, ``fmtSize``,
``fmtDate``, ``fileIcon``); here they are ordinary Python running under Pyodide
in the browser and CPython on the server, so there is one implementation, one
set of edge cases, and they are unit-testable without a browser.

Keep this module dependency-free: it must import cleanly under Pyodide, which
means standard library only.
"""
from __future__ import annotations

import posixpath
from datetime import datetime, timezone
from typing import Iterable

# ── Remote paths ──────────────────────────────────────────────────────────────
# Remote hosts are POSIX, so posixpath is correct regardless of the OS running
# this code. os.path would use backslashes when the server runs on Windows.


def join_path(base: str, name: str) -> str:
    """Join a remote directory and a child name."""
    return posixpath.join(base or "/", name)


def parent_path(path: str) -> str:
    """The parent of a remote path; ``/`` is its own parent."""
    normalized = (path or "/").rstrip("/")
    if not normalized:
        return "/"
    parent = posixpath.dirname(normalized)
    return parent or "/"


def breadcrumbs(path: str) -> list[dict]:
    """
    Split a remote path into ``[{"label", "path"}]`` crumbs, root first.

    >>> [c["label"] for c in breadcrumbs("/var/log/nginx")]
    ['/', 'var', 'log', 'nginx']
    """
    crumbs = [{"label": "/", "path": "/"}]
    current = ""
    for part in (path or "/").strip("/").split("/"):
        if not part:
            continue
        current = f"{current}/{part}"
        crumbs.append({"label": part, "path": current})
    return crumbs


def is_safe_name(name: str) -> bool:
    """Reject names that would escape their directory or confuse the remote."""
    if not name or name in (".", ".."):
        return False
    return "/" not in name and "\0" not in name


# ── Local names for downloads ─────────────────────────────────────────────────
# A remote Linux host allows names the downloading machine may not. Runs in the
# browser, on the whole list of a folder download before any bytes move, so a
# renamed directory is renamed the same way for every file under it.

_WINDOWS_FORBIDDEN = set('<>:"/\\|?*') | {chr(code) for code in range(32)}
_WINDOWS_RESERVED = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{n}" for n in range(1, 10)}
    | {f"LPT{n}" for n in range(1, 10)}
)


def windows_safe_name(name: str) -> str:
    """
    One path segment, made valid on Windows.

    Forbidden characters become ``_``; trailing dots and spaces are dropped
    (Windows strips them silently, so ``a.`` and ``a`` would collide); a
    reserved device name gets a ``_`` on its stem, since ``CON.log`` is still
    the console whatever the extension.
    """
    cleaned = "".join("_" if char in _WINDOWS_FORBIDDEN else char for char in name)
    cleaned = cleaned.rstrip(". ") or "_"
    stem, dot, extension = cleaned.partition(".")
    if stem.rstrip(" ").upper() in _WINDOWS_RESERVED:
        cleaned = f"{stem}_{dot}{extension}"
    return cleaned


# Extensions that are one extension, as browsers number them: backup (2).tar.gz.
_COMPOUND_EXTENSIONS = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")


def numbered_name(name: str, n: int, is_dir: bool) -> str:
    """``photo (2).jpg``; a directory, or a dotfile, is numbered at the end."""
    lowered = name.lower()
    for compound in _COMPOUND_EXTENSIONS:
        if not is_dir and lowered.endswith(compound) and len(name) > len(compound):
            cut = len(name) - len(compound)
            return f"{name[:cut]} ({n}){name[cut:]}"
    stem, dot, extension = name.rpartition(".")
    if is_dir or not dot or not stem:
        return f"{name} ({n})"
    return f"{stem} ({n}).{extension}"


class LocalNames:
    """
    Maps remote relative paths to local ones for one folder download.

    ``windows`` cleans each segment with :func:`windows_safe_name`.
    ``case_insensitive`` (Windows, and macOS by default) treats ``Report.txt``
    and ``report.txt`` as one name. Either way, two names that come out the
    same get `` (2)``, `` (3)``... rather than the second overwriting the
    first, which the browser would do without a word.
    """

    def __init__(self, windows: bool = False, case_insensitive: bool = False) -> None:
        self.windows = windows
        self.case_insensitive = case_insensitive
        self.renamed = 0
        self._dirs: dict[str, str] = {"": ""}       # remote dir -> local dir
        self._taken: dict[str, set[str]] = {}       # local dir -> claimed keys
        self._files: dict[str, str] = {}            # remote file -> local file

    def _key(self, name: str) -> str:
        return name.casefold() if self.case_insensitive else name

    def _claim(self, local_parent: str, name: str, is_dir: bool) -> str:
        wanted = windows_safe_name(name) if self.windows else name
        taken = self._taken.setdefault(local_parent, set())
        candidate, n = wanted, 1
        while self._key(candidate) in taken:
            n += 1
            candidate = numbered_name(wanted, n, is_dir)
        taken.add(self._key(candidate))
        if candidate != name:
            self.renamed += 1
        return candidate

    def _dir(self, remote_dir: str) -> str:
        if remote_dir not in self._dirs:
            parent, _, name = remote_dir.rpartition("/")
            local_parent = self._dir(parent)
            local = self._claim(local_parent, name, is_dir=True)
            self._dirs[remote_dir] = f"{local_parent}/{local}" if local_parent else local
        return self._dirs[remote_dir]

    def map_dir(self, relative: str) -> str:
        """The local path for one remote directory, ``/``-separated."""
        return self._dir("/".join(part for part in relative.split("/") if part))

    def map(self, relative: str) -> str:
        """The local path for one remote file, ``/``-separated."""
        relative = "/".join(part for part in relative.split("/") if part)
        if relative not in self._files:
            parent, _, name = relative.rpartition("/")
            local_parent = self._dir(parent)
            local = self._claim(local_parent, name, is_dir=False)
            self._files[relative] = f"{local_parent}/{local}" if local_parent else local
        return self._files[relative]


# ── Display formatting ────────────────────────────────────────────────────────


def format_size(num_bytes: int | None) -> str:
    """Human-readable byte count. Sort on the raw value, not this string."""
    size = float(num_bytes or 0)
    if size < 1024:
        return f"{int(size)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024.0
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
    return f"{size:.1f} TB"


def format_mtime(epoch: int | None) -> str:
    """Local-time ``YYYY-MM-DD HH:MM`` for an epoch, or ``""`` for falsy input."""
    if not epoch:
        return ""
    try:
        moment = datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone()
    except (OverflowError, OSError, ValueError):
        return ""
    return moment.strftime("%Y-%m-%d %H:%M")


def format_mode(mode: int | None) -> str:
    """Octal permission bits, e.g. ``0755``."""
    if not mode:
        return ""
    return format(mode & 0o7777, "04o")


# ── Icons ─────────────────────────────────────────────────────────────────────
# MDI class names only. wapyt renders these as a class, never as text, so an
# unmapped value degrades to blank space rather than typesetting its own name.

_EXTENSION_ICONS = {
    "mdi-language-python": {"py", "pyi", "pyw"},
    "mdi-language-javascript": {"js", "mjs", "cjs", "jsx"},
    "mdi-language-typescript": {"ts", "tsx"},
    "mdi-language-html5": {"html", "htm"},
    "mdi-language-css3": {"css", "scss", "sass", "less"},
    "mdi-code-json": {"json", "jsonl"},
    "mdi-console": {"sh", "bash", "zsh", "fish", "ps1"},
    "mdi-cog": {"conf", "cfg", "ini", "toml", "yaml", "yml", "env"},
    "mdi-file-document-outline": {"txt", "md", "rst", "log", "csv"},
    "mdi-file-image": {"png", "jpg", "jpeg", "gif", "svg", "webp", "bmp", "ico"},
    "mdi-zip-box": {"zip", "gz", "tgz", "bz2", "xz", "tar", "7z", "rar", "zst"},
    "mdi-file-pdf-box": {"pdf"},
    "mdi-database": {"db", "sqlite", "sqlite3", "sql"},
    "mdi-key": {"pem", "key", "crt", "cer", "pub"},
    "mdi-music": {"mp3", "wav", "flac", "ogg", "m4a"},
    "mdi-movie": {"mp4", "mkv", "avi", "mov", "webm"},
}

_ICON_BY_EXTENSION = {
    extension: icon
    for icon, extensions in _EXTENSION_ICONS.items()
    for extension in extensions
}


def file_icon(name: str, is_dir: bool = False, is_link: bool = False) -> str:
    """MDI class for a remote entry."""
    if is_dir:
        return "mdi-folder"
    if is_link:
        return "mdi-link-variant"
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return _ICON_BY_EXTENSION.get(extension, "mdi-file-outline")


# What each connection type can do. Imported by the browser (which tabs a pane
# gets, the editor's default port) and by the server (validation, which
# protocol the file pool dials), so the two can never disagree.
#
# ``desktop`` is a remote desktop over VNC. ``tunnel`` marks the types a VNC
# profile may ride through: anything that logs in over SSH.
SESSION_TYPES = {
    "ssh": {"label": "SSH", "port": 22, "terminal": True, "files": True,
            "desktop": False, "tunnel": True},
    "telnet": {"label": "Telnet", "port": 23, "terminal": True, "files": False,
               "desktop": False, "tunnel": False},
    "sftp": {"label": "SFTP (files only)", "port": 22, "terminal": False, "files": True,
             "desktop": False, "tunnel": True},
    "ftp": {"label": "FTP (files only)", "port": 21, "terminal": False, "files": True,
            "desktop": False, "tunnel": False},
    "vnc": {"label": "VNC (remote desktop)", "port": 5900, "terminal": False, "files": False,
            "desktop": True, "tunnel": False},
    # Offered only where guacd is set up (GANXTERM_GUACD, #55); see guacd.py.
    "rdp": {"label": "RDP (Windows desktop)", "port": 3389, "terminal": False, "files": False,
            "desktop": True, "tunnel": False},
}

# The RDP settings a site can carry in sessions.options (#56). Shared with the
# browser for the editor; validated by SessionService.
RDP_SECURITY = (
    ("any", "Negotiate (default)"),
    ("nla", "NLA (Network Level Authentication)"),
    ("tls", "TLS"),
    ("rdp", "RDP security (legacy: weak, no certificate to check)"),
)
RDP_RESIZE = (
    ("display-update", "Follow the pane (display update)"),
    ("reconnect", "Follow the pane (reconnect)"),
    ("none", "Fixed size"),
)
# guacd's server-layout values: the keyboard layout of the remote session.
RDP_KEYBOARDS = (
    ("en-us-qwerty", "English (US)"),
    ("en-gb-qwerty", "English (UK)"),
    ("de-de-qwertz", "German"),
    ("de-ch-qwertz", "German (Switzerland)"),
    ("fr-fr-azerty", "French"),
    ("fr-be-azerty", "French (Belgium)"),
    ("fr-ch-qwertz", "French (Switzerland)"),
    ("es-es-qwerty", "Spanish"),
    ("es-latam-qwerty", "Spanish (Latin America)"),
    ("it-it-qwerty", "Italian"),
    ("pt-br-qwerty", "Portuguese (Brazil)"),
    ("pt-pt-qwerty", "Portuguese"),
    ("sv-se-qwerty", "Swedish"),
    ("da-dk-qwerty", "Danish"),
    ("no-no-qwerty", "Norwegian"),
    ("fi-fi-qwerty", "Finnish"),
    ("hu-hu-qwertz", "Hungarian"),
    ("tr-tr-qwerty", "Turkish"),
    ("ja-jp-qwerty", "Japanese"),
    ("failsafe", "Unicode (any layout, fallback)"),
)

# Performance (#74): a preset sets guacd's colour depth and the Windows
# effects that cost bandwidth. "custom" takes them from the site instead.
RDP_PERFORMANCE = (
    ("best", "Best quality (fast network)"),
    ("balanced", "Balanced (default)"),
    ("slow", "Slow link"),
    ("custom", "Custom"),
)
RDP_COLOR_DEPTHS = (
    ("", "Server's choice"),
    ("32", "True colour (32-bit)"),
    ("24", "24-bit"),
    ("16", "High colour (16-bit)"),
    ("8", "256 colours (8-bit)"),
)
# The effects, in the order the editor shows them: option key, guacd
# parameter, label.
RDP_EFFECTS = (
    ("wallpaper", "enable-wallpaper", "Wallpaper"),
    ("theming", "enable-theming", "Themes"),
    ("font_smoothing", "enable-font-smoothing", "Font smoothing"),
    ("window_drag", "enable-full-window-drag", "Show window contents while dragging"),
    ("composition", "enable-desktop-composition", "Desktop composition (Aero)"),
    ("animations", "enable-menu-animations", "Menu animations"),
)
_ALL_EFFECTS = {key: True for key, _param, _label in RDP_EFFECTS}
_NO_EFFECTS = {key: False for key, _param, _label in RDP_EFFECTS}
RDP_PRESETS = {
    "best": {"color_depth": "32", **_ALL_EFFECTS},
    "balanced": {"color_depth": "", **_NO_EFFECTS, "theming": True, "font_smoothing": True},
    "slow": {"color_depth": "16", **_NO_EFFECTS},
}


def rdp_look(options: dict) -> dict:
    """
    Colour depth and effects for a site's options (#74). A preset gives its
    own values; "custom" takes each from the options, falling back to
    Balanced for anything unset. Unknown presets are Balanced.
    """
    performance = options.get("performance") or "balanced"
    if performance in RDP_PRESETS:
        return dict(RDP_PRESETS[performance])
    look = dict(RDP_PRESETS["balanced"])
    depth = str(options.get("color_depth") or "")
    if depth in {key for key, _label in RDP_COLOR_DEPTHS}:
        look["color_depth"] = depth
    for key, _param, _label in RDP_EFFECTS:
        if key in options:
            look[key] = bool(options[key])
    return look


def session_caps(session_type: str | None) -> dict:
    """The capability row for a type; an unknown type is treated as SSH."""
    return SESSION_TYPES.get(session_type or "ssh", SESSION_TYPES["ssh"])


# A shared site where each person logs in themselves (#43). The server says
# these; the page asks for a login when it sees one.
LOGIN_NEEDED = "This site needs your own login."
LOGIN_REFUSED = "Your login for this site was refused."


def own_login_fields(session_type: str) -> tuple:
    """What a person's own login to a site of this type consists of."""
    return {
        "ssh": ("username", "password", "private_key", "passphrase"),
        "sftp": ("username", "password", "private_key", "passphrase"),
        "ftp": ("username", "password"),
        "vnc": ("password",),
        "rdp": ("username", "password"),
    }.get(session_type or "ssh", ())


def session_icon(session_type: str) -> str:
    """MDI class for a saved connection profile."""
    return {
        "telnet": "mdi-console-network",
        "sftp": "mdi-folder-key-network",
        "ftp": "mdi-folder-network-outline",
        "vnc": "mdi-monitor",
        "rdp": "mdi-microsoft-windows",
    }.get(session_type, "mdi-server")


# ── Client-side filtering ─────────────────────────────────────────────────────
# Running in the browser, so a large listing can be filtered without a round
# trip. This is the payoff of having real Python client-side: fnmatch and the
# rest of the stdlib instead of a JavaScript reimplementation.


def glob_filter(entries: Iterable[dict], pattern: str, key: str = "name") -> list[dict]:
    """
    Entries whose ``key`` matches a shell glob (``*.log``), case-insensitively.

    An empty pattern returns everything, so this is safe to call on every
    keystroke.
    """
    from fnmatch import fnmatch

    needle = (pattern or "").strip()
    if not needle:
        return list(entries)
    if not any(char in needle for char in "*?["):
        needle = f"*{needle}*"
    lowered = needle.lower()
    return [
        entry for entry in entries if fnmatch(str(entry.get(key, "")).lower(), lowered)
    ]
