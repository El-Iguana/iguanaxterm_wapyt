"""
Binary file transfer over SFTP: plain FastAPI routes, deliberately not BFF.

A JSON BFF would mean base64 — a third larger on the wire, and the whole
payload resident in Pyodide's heap on the way past. The dhxpyt rewrite did
exactly that. These routes stream instead, so a multi-gigabyte file costs a
buffer, not its own size, on either side.

The browser reaches them with an ordinary ``fetch``/``XMLHttpRequest`` carrying
the same session cookie, so they share the app's authentication.

Transfers run on their own connection pool. A queued folder download holds one
SFTP channel for as long as it takes, and sharing the interactive pool would
freeze the file browser behind it — which is what happened in the original app.
"""
from __future__ import annotations

import asyncio
import hmac
import logging

import anyio
import posixpath
import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.requests import ClientDisconnect

from services.auth import current_user_id
from services.access import resolve_files
from services.paths import is_safe_name
from services import ftp as ftp_helpers
from services import http_ranges
from services import ssh as ssh_helpers
from services.pool import transfer_pool

logger = logging.getLogger("iguanaxterm.transfer")

router = APIRouter(prefix="/files")

# 256 KiB balances syscall overhead against peak memory per in-flight transfer.
_CHUNK = 256 * 1024

# transfer_pool is separate from the interactive sftp_pool on purpose -- see
# the module docstring. Both live in pool.py.


def _require_user(request: Request) -> int:
    session = getattr(request, "session", None)
    user = session.get("user") if session else None
    user_id = current_user_id(user if isinstance(user, dict) else None)
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user_id


def _require_csrf(request: Request) -> None:
    """
    Mirror pytincture's CSRF check for our own state-changing routes.

    pytincture validates CSRF inside its BFF handler, which these plain routes
    never pass through. The session cookie is SameSite=lax, so a cross-site
    POST is already blocked, but a route that writes to a remote host should
    not depend on a cookie attribute a deployment can override.
    """
    session = getattr(request, "session", None)
    expected = (session or {}).get("csrf_token", "")
    supplied = request.headers.get("x-csrf-token", "")
    if not expected or not supplied or not hmac.compare_digest(str(expected), supplied):
        raise HTTPException(status_code=403, detail="CSRF validation failed")


def _require_profile(request: Request, session_id: int) -> tuple[int, dict]:
    user_id = _require_user(request)
    # The one access check (#38), with the list's file permission.
    profile, reason = resolve_files(int(session_id), user_id)
    if profile is None:
        status = 404 if reason == "Session not found" else 403
        raise HTTPException(status_code=status, detail=reason)
    return user_id, profile


def _safe_relative(relative: str) -> str:
    """
    Validate a client-supplied folder-relative path for a directory upload.

    ``webkitRelativePath`` is attacker-influencable in principle, so each
    segment is checked rather than trusting the joined string.
    """
    parts = [part for part in (relative or "").split("/") if part]
    if not parts:
        raise HTTPException(status_code=400, detail="Invalid path")
    for part in parts:
        if not is_safe_name(part):
            raise HTTPException(status_code=400, detail="Invalid path segment")
    return "/".join(parts)


def open_at(sftp, path: str, offset: int):
    """
    A read handle positioned at ``offset``.

    paramiko opens and then seeks (its prefetch starts from the position, so
    read-ahead still applies). FTP has to be told before RETR is sent, so the
    adapter takes the offset up front and issues REST.
    """
    if isinstance(sftp, ftp_helpers.FTPFiles):
        return sftp.open(path, "rb", offset=offset)
    handle = sftp.open(path, "rb")
    if offset:
        handle.seek(offset)
    return handle


@router.get("/{session_id}/download")
async def download(request: Request, session_id: int, path: str) -> StreamingResponse:
    """
    Stream one remote file to the browser, whole or from a byte range.

    ``Range: bytes=N-`` gets 206 and the rest of the file: that is how an
    interrupted download resumes, both the page's own retry and the browser's
    download manager on the fallback path. Every response carries a validator,
    and a resume sends it back in ``If-Range``; if the file changed in between,
    the range is dropped and the whole new file sent (200), so two versions are
    never spliced together.
    """
    user_id, profile = _require_profile(request, session_id)
    loop = asyncio.get_running_loop()

    def _stat():
        conn = transfer_pool.acquire(user_id, int(session_id), profile)
        with conn.lock:
            attrs = conn.sftp.stat(path)
            conn.last_used = time.monotonic()
        return conn, int(attrs.st_size or 0), attrs.st_mtime

    try:
        conn, size, mtime = await loop.run_in_executor(None, _stat)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found")
    except (ssh_helpers.SSHUnavailable, ftp_helpers.FTPUnavailable) as exc:
        # 503, not 400: the request was fine, the host was not.
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    etag = http_ranges.make_etag(size, mtime)
    headers = {
        # RFC 5987 form so non-ASCII names survive. Only the anchor fallback
        # reads this; a picker download names the file from the handle.
        "Content-Disposition": f"attachment; filename*=UTF-8''{_quote(posixpath.basename(path) or 'download')}",
        "Accept-Ranges": "bytes",
        "ETag": etag,
    }
    modified = http_ranges.last_modified(mtime)
    if modified:
        headers["Last-Modified"] = modified

    wanted = None
    if http_ranges.if_range_allows(request.headers.get("if-range"), etag, mtime):
        try:
            wanted = http_ranges.parse_range(request.headers.get("range"), size)
        except http_ranges.RangeNotSatisfiable:
            raise HTTPException(
                status_code=416, detail="Range not satisfiable",
                headers={"Content-Range": f"bytes */{size}", **headers},
            )
    first, last = wanted if wanted else (0, size - 1)
    length = max(0, last - first + 1)

    def _open():
        with conn.lock:
            conn.last_used = time.monotonic()
            handle = open_at(conn.sftp, path, first)
            if hasattr(handle, "prefetch") and length:
                handle.prefetch(size)
            return handle

    try:
        handle = await loop.run_in_executor(None, _open)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    def _finish(complete: bool) -> None:
        try:
            handle.close()
        except Exception:
            pass
        conn.last_used = time.monotonic()
        conn.lock.release()
        if not complete:
            # Cut short: paramiko's read-ahead may still have replies in
            # flight on this channel, and the next request would read them as
            # its own ("Garbage packet received"). Start the next one fresh.
            transfer_pool.discard(user_id, int(session_id), conn)

    async def _stream():
        """
        The pooled channel is single-threaded, so the transfer holds its lock
        from first byte to last -- and must give it back however it ends.

        This used to be a plain generator holding the lock across ``yield``.
        When the browser went away mid-download (a dropped connection, a
        cancel in the queue) Starlette just stopped iterating: the generator
        sat suspended with the lock, and the next request on that session
        waited forever -- or, once garbage collection closed the handle from
        some other thread outside the lock, broke the channel. An async
        generator's ``finally`` runs when Starlette cancels it, and the shield
        keeps that cancellation from cutting the cleanup short.
        """
        remaining = length
        await loop.run_in_executor(None, conn.lock.acquire)
        try:
            while remaining > 0:
                chunk = await loop.run_in_executor(None, handle.read, min(_CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(_finish, remaining == 0)

    headers["Content-Length"] = str(length)  # the browser shows progress from this
    status = 200
    if wanted:
        status = 206
        headers["Content-Range"] = f"bytes {first}-{last}/{size}"
    return StreamingResponse(
        _stream(), status_code=status, media_type="application/octet-stream", headers=headers
    )


# Non-file form fields are a path and a relative path; anything bigger is not
# ours. Bounds what one part can make the server hold before the file arrives.
_MAX_FIELD_BYTES = 16 * 1024


class _UploadParts:
    """
    Callbacks for python-multipart's push parser.

    Collects the small text fields, and queues the file part's bytes for the
    route to drain after each ``write()``. The queue never holds more than one
    network read's worth, so memory does not grow with the file.
    """

    def __init__(self) -> None:
        self.fields: dict[str, str] = {}
        self.filename: Optional[str] = None
        self.file_started = False
        self.file_ended = False
        self.pending: list[bytes] = []
        self._headers: dict[bytes, bytes] = {}
        self._field = b""
        self._value = b""
        self._name = ""
        self._buffer = bytearray()

    def callbacks(self) -> dict:
        return {
            "on_part_begin": self._part_begin,
            "on_header_field": self._header_field,
            "on_header_value": self._header_value,
            "on_header_end": self._header_end,
            "on_headers_finished": self._headers_finished,
            "on_part_data": self._part_data,
            "on_part_end": self._part_end,
        }

    def _part_begin(self) -> None:
        self._headers = {}
        self._name = ""
        self._buffer = bytearray()

    def _header_field(self, data: bytes, start: int, end: int) -> None:
        self._field += data[start:end]

    def _header_value(self, data: bytes, start: int, end: int) -> None:
        self._value += data[start:end]

    def _header_end(self) -> None:
        self._headers[self._field.lower()] = self._value
        self._field = self._value = b""

    def _headers_finished(self) -> None:
        _, options = parse_options_header(self._headers.get(b"content-disposition", b""))
        self._name = options.get(b"name", b"").decode("utf-8", "replace")
        if self._name == "file":
            self.filename = options.get(b"filename", b"").decode("utf-8", "replace")
            self.file_started = True

    def _part_data(self, data: bytes, start: int, end: int) -> None:
        if self._name == "file":
            self.pending.append(bytes(data[start:end]))
            return
        self._buffer += data[start:end]
        if len(self._buffer) > _MAX_FIELD_BYTES:
            raise HTTPException(status_code=400, detail="Form field too large")

    def _part_end(self) -> None:
        if self._name == "file":
            self.file_ended = True
        elif self._name:
            self.fields[self._name] = self._buffer.decode("utf-8", "replace")


@router.post("/{session_id}/upload")
async def upload(request: Request, session_id: int) -> dict:
    """
    Stream one uploaded file to the remote directory.

    The multipart body is parsed *here*, as it arrives, rather than by
    FastAPI's ``Form``/``File`` parameters. Those parse the whole body before
    the handler runs: the file is spooled to local disk first, and it happens
    before the CSRF and ownership checks below, so anyone could make the
    server buffer an arbitrarily large body. Now nothing is read until the
    caller is known, and the bytes go straight to the remote.

    This route is the one path exempt from the app-wide 2 MiB body limit (see
    ``service.py``); ``GANXTERM_MAX_UPLOAD_BYTES`` caps it instead.

    The form carries ``path`` and optionally ``relative_path`` (a
    folder-relative position for a directory upload, whose intervening
    directories are created as needed), then ``file``. wapyt sends the fields
    first, so the destination is known by the time the file's bytes arrive.
    """
    _require_csrf(request)
    user_id, profile = _require_profile(request, session_id)

    content_type, options = parse_options_header(request.headers.get("content-type"))
    boundary = options.get(b"boundary")
    if content_type != b"multipart/form-data" or not boundary:
        raise HTTPException(status_code=400, detail="Expected multipart/form-data")

    loop = asyncio.get_running_loop()
    try:
        conn = await loop.run_in_executor(
            None, lambda: transfer_pool.acquire(user_id, int(session_id), profile)
        )
    except (ssh_helpers.SSHUnavailable, ftp_helpers.FTPUnavailable) as exc:
        logger.warning("upload failed: session %s unreachable: %s", session_id, exc)
        raise HTTPException(status_code=503, detail=str(exc))
    except PermissionError as exc:   # their own login was refused (#43), or taken away
        logger.warning("upload refused: session %s: %s", session_id, exc)
        raise HTTPException(status_code=403, detail=str(exc))
    except ssh_helpers.HostKeyChanged as exc:
        logger.warning("upload refused: session %s host key changed: %s", session_id, exc)
        raise HTTPException(status_code=409, detail=str(exc))

    parts = _UploadParts()
    parser = MultipartParser(boundary, parts.callbacks())
    handle = None
    remote_path = ""
    written = 0
    finished = False

    def _destination() -> tuple[str, str, str]:
        base = (parts.fields.get("path") or "/").rstrip("/") or "/"
        relative = parts.fields.get("relative_path")
        if relative:
            remote = posixpath.join(base, _safe_relative(relative))
            return base, remote, posixpath.dirname(remote)
        name = posixpath.basename(parts.filename or "")
        if not is_safe_name(name):
            raise HTTPException(status_code=400, detail="Invalid filename")
        return base, posixpath.join(base, name), base

    def _prepare(base: str, remote: str, parent: str):
        if parent != base:
            _mkdir_p(conn.sftp, parent)
        opened = conn.sftp.open(remote, "wb")
        opened.set_pipelined(True)
        return opened

    # The pooled channel is single-threaded. Waiting for it on a worker keeps
    # the event loop free: a plain `with conn.lock:` here would stall every
    # other request for as long as a download on this session holds it.
    await loop.run_in_executor(None, conn.lock.acquire)
    try:
        async for chunk in request.stream():
            parser.write(chunk)
            if parts.file_started and handle is None:
                base, remote_path, parent = _destination()
                try:
                    handle = await loop.run_in_executor(None, _prepare, base, remote_path, parent)
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
            if parts.pending:
                data = b"".join(parts.pending)
                parts.pending.clear()
                await loop.run_in_executor(None, handle.write, data)
                written += len(data)
                conn.last_used = time.monotonic()
        parser.finalize()

        if handle is None or not parts.file_ended:
            raise HTTPException(status_code=400, detail="No file in the upload")
        await loop.run_in_executor(None, handle.close)
        finished = True
    except HTTPException as exc:
        logger.warning(
            "upload failed: session %s, %s, %d bytes written: %s",
            session_id, remote_path or "(no destination yet)", written, exc.detail,
        )
        raise
    except ClientDisconnect:
        # Cancelled in the queue, or the tab went away.
        logger.info("upload cancelled: session %s, %s, %d bytes written",
                    session_id, remote_path, written)
        raise HTTPException(status_code=499, detail="Upload cancelled")
    except Exception as exc:
        # The browser only sees a 400 with the message; keep the traceback here.
        logger.warning(
            "upload failed: session %s, %s, %d bytes written: %r",
            session_id, remote_path or "(no destination yet)", written, exc,
            exc_info=True,
        )
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        if handle is not None and not finished:
            # A half-written file under the real name looks like a good copy.
            # Take it away; the queue shows the upload as failed.
            def _discard() -> None:
                try:
                    handle.close()
                except Exception:
                    pass
                try:
                    conn.sftp.remove(remote_path)
                except Exception:
                    pass

            await loop.run_in_executor(None, _discard)
        conn.last_used = time.monotonic()
        conn.lock.release()

    return {"ok": True, "path": remote_path, "bytes": written}


def _mkdir_p(sftp, directory: str) -> None:
    """Create a remote directory and any missing parents."""
    parts = [part for part in directory.split("/") if part]
    current = ""
    for part in parts:
        current = f"{current}/{part}"
        try:
            sftp.stat(current)
        except IOError:
            sftp.mkdir(current)


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")
