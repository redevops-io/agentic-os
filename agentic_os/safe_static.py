"""Static files that answer 404 for a path that cannot name a file, and 500 for anything else that goes wrong.

Starlette's ``StaticFiles`` joins the request path onto the served directory and asks the operating system about the result. Where the
path is not valid for the operating system, that is an exception it does not catch: on Windows a ``:`` in a component (``approval:writes/x``,
a drive letter, an alternate data stream) is ``OSError`` WinError 123 and a path across drives is ``ValueError`` from ``commonpath``, so a
request that no route had claimed came back as a 500 instead of a 404 (found in the 0.1.9 candidate acceptance, sweep state ``previous``).

Two guards, both before anything is read:

* the request path itself (as the server decoded it) is refused when it carries something no served file has: NUL, a backslash, a ``..``
  segment, a ``:`` in any segment, or more than ``MAX_PATH`` characters. That is the same on every operating system;
* the operating system's own answer about a path that passed is read for exactly the errors that mean "no such file here" (``PATH_ERRNOS``,
  and the Windows errors ``WIN_PATH_ERRORS``): those are a 404. Any other error, including one from reading a file that exists, is not
  hidden: it is logged and raised, so it is a 500.

Starlette's own containment check stays (the resolved path must lie inside the directory; a symlink out of it is not served).

Content types come from ``agentic_os.mime_types`` (made ready when the first instance is built), never only from the operating
system's ``mime.types`` files: in the Mac App Store sandbox reading one raised on every file, and every script and stylesheet was a 500.
Any exception that still turns a request into a 500 is logged with its class and the request path, so the next one is diagnosable.
"""
from __future__ import annotations

import errno
import logging
import re
from typing import Any

from fastapi import HTTPException
from fastapi.staticfiles import StaticFiles

_LOG = logging.getLogger("agentic_os.safe_static")
MAX_PATH = 1024
#: what the operating system says about a path that is not valid or does not exist (not about a file that exists and cannot be read)
PATH_ERRNOS = frozenset(e for e in (errno.EINVAL, errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG, getattr(errno, "ELOOP", None)) if e)
#: Windows: ERROR_FILE_NOT_FOUND 2, ERROR_PATH_NOT_FOUND 3, ERROR_INVALID_NAME 123, ERROR_BAD_PATHNAME 161, ERROR_FILENAME_EXCED_RANGE 206,
#: ERROR_DIRECTORY 267, ERROR_BAD_NETPATH 53, ERROR_BAD_NET_NAME 67
WIN_PATH_ERRORS = frozenset({2, 3, 53, 67, 123, 161, 206, 267})
_DRIVE = re.compile(r"^[A-Za-z]:")


def unsafe_request_path(path: str) -> bool:
    """True for a decoded URL path that no served file can have."""
    if not isinstance(path, str) or len(path) > MAX_PATH or "\x00" in path or "\\" in path:
        return True
    for part in path.split("/"):
        if part == ".." or ":" in part or _DRIVE.match(part):
            return True
    return False


def is_path_error(exc: BaseException) -> bool:
    """Whether ``exc`` only says that this path is not a valid path or names nothing here."""
    if isinstance(exc, ValueError):                 # embedded NUL; ``commonpath`` over two drives
        return True
    if isinstance(exc, OSError) and not isinstance(exc, PermissionError):
        return getattr(exc, "winerror", None) in WIN_PATH_ERRORS or exc.errno in PATH_ERRNOS
    return False


class SafeStaticFiles(StaticFiles):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        from agentic_os.mime_types import ensure_mime_types
        ensure_mime_types()
        super().__init__(*args, **kwargs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001  (logged, then re-raised: still a 500)
            if not getattr(exc, "_agentic_os_logged", False):
                raw = scope.get("path", "") if isinstance(scope, dict) else ""
                _LOG.error("static file response failed for %r (%s: %s)", str(raw)[:200], type(exc).__name__, exc)
            raise

    async def get_response(self, path: str, scope: Any):
        raw = scope.get("path", "") if isinstance(scope, dict) else ""
        if unsafe_request_path(raw):
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)

    def lookup_path(self, path: str):
        if "\x00" in path or ":" in path or any(part == ".." for part in re.split(r"[\\/]", path)):
            return "", None                          # a ':' is a drive or an alternate data stream on Windows (``index.html::$DATA`` IS ``index.html`` there); no served file has one
        try:
            return super().lookup_path(path)
        except Exception as exc:  # noqa: BLE001  (re-raised unless it only says the path is not valid)
            if is_path_error(exc):
                return "", None
            _LOG.error("static file lookup failed (%s: %s)", type(exc).__name__, exc)
            try:
                exc._agentic_os_logged = True  # type: ignore[attr-defined]   (get_response does not log it twice)
            except AttributeError:
                pass
            raise
