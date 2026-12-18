"""Folders the user granted to the Mac App Store build through the launcher's "Choose folder", as the sidecar sees them.

Why: the Mac App Store build runs in the App Sandbox. The sidecar can read its own container and nothing of the user's
files. Typing ``~/Downloads/contracts`` into Projects' Local files form therefore found nothing. The user grants a folder
in the LAUNCHER window, and macOS gives that access to the launcher. The sidecar is a nested ``app-sandbox`` + ``inherit``
child of the launcher and shares its sandbox, so it can read the folder while the launcher holds the access:
- the launcher creates an app-scoped, security-scoped bookmark and keeps it in the container;
- it resolves the bookmark at every start and calls ``startAccessingSecurityScopedResource``;
- it stops accessing when the user removes the folder.

The sidecar itself resolves no bookmark. This was measured (``docs/release/MAC_APP_STORE.md`` section 12): an ``inherit``
child whose signing identifier differs from the app's cannot resolve the app's bookmarks (CFError 259). The access the
parent starts reaches its running children at once, and ends for them when the parent stops.

What this module holds: the list of granted folders the launcher last reported. The launcher writes one JSON line on the
sidecar's stdin, the pipe that only it holds and that is already the lifetime tether:
``{"folder_grants": ["/Users/me/Downloads/contracts", ...]}``. It writes the line at start and after every change. The
sidecar reads it only when started with ``serve --exit-on-stdin-eof --folder-grants-on-stdin``, which only the Mac App
Store launcher passes. A record that is not exactly that shape, or a line over :data:`MAX_LINE` bytes, empties the list
(fail closed). Nothing is read from a file or the environment, and nothing is persisted here.

What a grant changes (``agentic_os/desktop_sources.py``): a folder that is one of these, or inside one, counts as picked by
the user. Connect & scan on a typed path then needs no Sidekick proposal. The folder policy
(``agentic_os/source_folder_policy.py``) still applies in full: a grant never makes a protected location registrable.
Every registration made because of a grant ends when the grant is withdrawn.
"""
from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import threading
import unicodedata
import weakref
from typing import Callable, Iterable, List, Optional, Tuple

RECORD_KEY = "folder_grants"
#: One record line: 64 folders of 4096 bytes each, JSON-escaped, fit.
MAX_LINE = 512 * 1024
MAX_FOLDERS = 64
MAX_PATH_CHARS = 4096
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
log = logging.getLogger(__name__)


def _key(path: str) -> str:
    """Comparison key: NFC, case-folded (APFS and HFS+ are case-insensitive by default; comparing case-insensitively can only
    match more spellings of the same granted folder, and every match still passes the folder policy and the OS's own check)."""
    return unicodedata.normalize("NFC", path).casefold()


def _valid(path: object) -> bool:
    return (isinstance(path, str) and 0 < len(path) <= MAX_PATH_CHARS and posixpath.isabs(path) and not _CONTROL.search(path)
            and path.strip("/") != "")


def parse_record(line: bytes) -> Optional[List[str]]:
    """The folders of one record line, or None when the line is not exactly ``{"folder_grants": [<absolute path>, ...]}``
    (at most :data:`MAX_FOLDERS` absolute paths, no control characters, not ``/``)."""
    if not isinstance(line, (bytes, bytearray)) or len(line) > MAX_LINE:
        return None
    try:
        obj = json.loads(bytes(line).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(obj, dict) or set(obj) != {RECORD_KEY}:
        return None
    folders = obj[RECORD_KEY]
    if not isinstance(folders, list) or len(folders) > MAX_FOLDERS or not all(_valid(p) for p in folders):
        return None
    return list(dict.fromkeys(folders))


class FolderGrants:
    """The granted folders, as real paths (every symlink resolved), and who wants to hear when they change."""

    def __init__(self, realpath: Callable[[str], str] = os.path.realpath):
        self._lock = threading.Lock()
        self._roots: Tuple[str, ...] = ()
        self._active = False
        self._realpath = realpath
        self._listeners: List[Callable[[], Optional[Callable[[Tuple[str, ...]], None]]]] = []

    @property
    def active(self) -> bool:
        """True once the launcher has reported grants (the Mac App Store build), even an empty list."""
        return self._active

    def roots(self) -> Tuple[str, ...]:
        return self._roots

    def replace(self, folders: Iterable[str]) -> Tuple[str, ...]:
        """Make ``folders`` the granted set. Each is resolved to its real path; one that cannot be resolved is kept as given (the
        launcher already holds the access, and the folder policy decides later). Listeners hear the new set after the swap."""
        roots: List[str] = []
        for f in folders:
            if not _valid(f):
                continue
            try:
                real = self._realpath(f)
            except (OSError, ValueError):
                real = f
            if _valid(real) and real not in roots:
                roots.append(real)
        new = tuple(roots[:MAX_FOLDERS])
        with self._lock:
            self._roots, self._active = new, True
            listeners = list(self._listeners)
        for ref in listeners:
            fn = ref()
            if fn is not None:
                try:
                    fn(new)
                except Exception as e:                      # noqa: BLE001 - one listener's failure does not stop the others
                    log.warning("folder grants: a listener failed (%s)", type(e).__name__)
        with self._lock:
            self._listeners = [r for r in self._listeners if r() is not None]
        return new

    def clear(self) -> None:
        self.replace(())

    def covering(self, real_path: str) -> Optional[str]:
        """The granted folder that is ``real_path`` or holds it, or None. ``real_path`` must already be resolved."""
        if not isinstance(real_path, str) or not real_path:
            return None
        k = _key(posixpath.normpath(real_path))
        for root in self._roots:
            r = _key(posixpath.normpath(root))
            if k == r or k.startswith(r.rstrip("/") + "/"):
                return root
        return None

    def add_listener(self, method: Callable[[Tuple[str, ...]], None]) -> None:
        """Called with the new roots after every change. A bound method is held weakly (an authority that is gone is not kept alive)."""
        ref = weakref.WeakMethod(method) if hasattr(method, "__self__") else (lambda m=method: m)
        with self._lock:
            self._listeners.append(ref)


#: The process's one set, fed by the launcher's records on stdin (``packaging/sidecar_main.py``).
GRANTS = FolderGrants()


def feed(line: bytes, grants: Optional[FolderGrants] = None) -> bool:
    """Apply one record line. A malformed line empties the set and returns False."""
    g = GRANTS if grants is None else grants
    folders = parse_record(line.rstrip(b"\r\n") if isinstance(line, (bytes, bytearray)) else line)
    if folders is None:
        g.clear()
        return False
    g.replace(folders)
    return True


def read_records(read: Callable[[int], bytes], grants: Optional[FolderGrants] = None, chunk: int = 4096,
                 on_line: Optional[Callable[[bytes], None]] = None) -> None:
    """Read record lines with ``read`` (``os.read`` on fd 0) until end of file. A line longer than :data:`MAX_LINE` empties the set
    and is skipped up to its newline. Returns at end of file or on a read error (both mean the launcher is gone).

    ``on_line`` (``packaging/sidecar_main.py``) receives every non-empty line instead of :func:`feed`, so that the same pipe can also
    carry the credential store's key record (``agentic_os/desktop_credentials.py``); it hands a folder-grants line to :func:`feed`."""
    buf = b""
    overflow = False
    while True:
        try:
            data = read(chunk)
        except OSError:
            return
        if not data:
            return
        buf += data
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            line, buf = buf[:nl], buf[nl + 1:]
            if overflow:
                overflow = False
                continue
            if line.strip():
                if on_line is not None:
                    on_line(line)
                else:
                    feed(line, grants)
        if len(buf) > MAX_LINE:
            buf = b""
            overflow = True
            (GRANTS if grants is None else grants).clear()
