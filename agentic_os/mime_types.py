"""Content types for the files this server serves, independent of the operating system's ``mime.types`` files.

Why this exists. Starlette's ``FileResponse`` asks ``mimetypes.guess_type`` for every static file. The first call runs
``mimetypes.init()``, which reads each file in ``mimetypes.knownfiles`` that ``os.path.isfile`` reports. On macOS that list
includes ``/etc/apache2/mime.types``: it exists, but the App Sandbox of the Mac App Store build refuses to open it, so ``init()``
raised ``PermissionError``. ``init()`` marks itself done before reading and keeps no database after the failure, so EVERY later
``guess_type`` call raised again: every script and stylesheet of the UI was a 500 and the page stayed blank (TestFlight build 1.0 (1);
reproduced under the sandbox, ``PermissionError: [Errno 1] Operation not permitted: '/etc/apache2/mime.types'``).

What this does, once, at startup (``ensure_mime_types``):

* ``mimetypes.init()`` as before, so every other type the host knows stays known;
* if that fails with ``OSError`` (a file that exists and cannot be read: a sandbox, a permission, an I/O error) or cannot be
  decoded, the system files
  are dropped (``mimetypes.knownfiles = []``) and Python's built-in table is loaded instead, with one warning;
* the types of the files the UI bundle and the About pages are made of are then registered explicitly, so they never depend on
  the host: a system file or the Windows registry may map ``.js`` to ``text/plain`` or ``application/x-javascript``, and a browser
  refuses a module script served as ``text/plain``. ``.js``/``.mjs`` are ``text/javascript`` (RFC 9239).
"""
from __future__ import annotations

import logging
import mimetypes
import threading

_LOG = logging.getLogger("agentic_os.mime_types")
_LOCK = threading.Lock()
_DONE = False

#: the extensions the served UI bundle is made of, with the type each must have whatever the host's tables say (every other
#: extension keeps the host's or Python's answer)
UI_TYPES: dict[str, str] = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/vnd.microsoft.icon",
    ".woff2": "font/woff2",
}


def ensure_mime_types(*, force: bool = False) -> str:
    """Make ``mimetypes`` usable and the UI types fixed. Idempotent; returns ``"system"`` when the host's files were read,
    ``"built-in"`` when they could not be and Python's own table is used, ``"already"`` when it had run before."""
    global _DONE
    with _LOCK:
        if _DONE and not force:
            return "already"
        try:
            mimetypes.init()
            source = "system"
        except (OSError, UnicodeError) as exc:     # a file that exists and cannot be read, or cannot be decoded
            _LOG.warning("the system's mime.types files cannot be read (%s: %s); using Python's built-in types",
                         type(exc).__name__, exc)
            mimetypes.knownfiles = []                  # init() reads these whenever it runs: never again
            mimetypes.init()
            source = "built-in"
        for ext, typ in UI_TYPES.items():
            mimetypes.add_type(typ, ext)
        _DONE = True
        return source


__all__ = ["UI_TYPES", "ensure_mime_types"]
