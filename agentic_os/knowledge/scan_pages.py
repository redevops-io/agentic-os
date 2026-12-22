"""Optional: read the scanned pages of a PDF through a separately supervised Docling worker (Context Runtime 0.7.5).

Off unless ``AGENTIC_OS_DOCUMENT_WORKER_SOCKET`` names the worker's Unix socket. With it off, nothing here runs and a PDF is read by
the native extractor alone, as before. The worker is a separate process the person sets up and runs (Context Runtime
``deploy/docling``); the app neither starts nor installs it and adds no model or Docling dependency.

Pages, not documents: the native extractor reads every page that has a text layer and reports the pages that have none. Each of those
pages is cut into its own one-page PDF and sent to the worker, so a scan inside an otherwise readable document is read too, and the text
of each page keeps the page number of the ORIGINAL file (the citation names the original page). This runs in the isolated extraction
child (``extract_worker``), under its memory limit; the worker's own memory is the worker's.

What is sent: the bytes of one page, over the socket, nothing else (no path, name or credential). What is accepted: Context Runtime's
``Worker.convert`` checks status ``ok``, the SHA-256 of the bytes sent, the model asked for, a parser identity, non-empty text and a
``DoclingDocument`` with pages. A page the worker did not convert (unavailable, busy, timeout, limit, invalid reply, or over the page
cap) stays unread and is reported as unread, never filled in.

Settings (environment of the app; the desktop passes them to its sidecar):

* ``AGENTIC_OS_DOCUMENT_WORKER_SOCKET``: absolute path of the worker's socket. It must be a socket owned by this user, in a directory
  that only this user may write; otherwise the worker is not used and the reason is reported.
* ``AGENTIC_OS_DOCUMENT_WORKER_MODEL``: ``500m`` (default), ``standard`` or ``2b`` (the worker must serve it).
* ``AGENTIC_OS_DOCUMENT_WORKER_TIMEOUT``: seconds per page, 1 to 600 (default 60).
* ``AGENTIC_OS_DOCUMENT_WORKER_PAGES``: scanned pages read per file, 1 to 100 (default 20); the rest stay unread.
"""
from __future__ import annotations

import io
import math
import os
import stat
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

ENV_SOCKET = "AGENTIC_OS_DOCUMENT_WORKER_SOCKET"
ENV_MODEL = "AGENTIC_OS_DOCUMENT_WORKER_MODEL"
ENV_TIMEOUT = "AGENTIC_OS_DOCUMENT_WORKER_TIMEOUT"
ENV_PAGES = "AGENTIC_OS_DOCUMENT_WORKER_PAGES"
MODELS = ("500m", "standard", "2b")
#: the most extra time one file may take with the worker, whatever the settings say (the extraction child's time limit grows by this)
MAX_EXTRA_SECONDS = 1800


@dataclass(frozen=True)
class ScanWorker:
    socket: str
    model: str = "500m"
    timeout: float = 60.0
    max_pages: int = 20

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Any) -> Optional["ScanWorker"]:
        """The settings the parent passed to the extraction child, or None when they are not exactly valid (the child then reads natively)."""
        try:
            w = cls(str(d["socket"]), str(d.get("model", "500m")), float(d.get("timeout", 60.0)), int(d.get("max_pages", 20)))
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        ok = (os.path.isabs(w.socket) and w.model in MODELS and math.isfinite(w.timeout) and 1 <= w.timeout <= 600 and 1 <= w.max_pages <= 100)
        return w if ok else None

    def extra_seconds(self) -> float:
        return min(MAX_EXTRA_SECONDS, self.timeout * self.max_pages)


def configured(env: Optional[Mapping[str, str]] = None) -> Tuple[Optional[ScanWorker], str]:
    """``(worker, "")`` when the worker is set up and usable, ``(None, why)`` otherwise (``why`` is "" when it is simply not set up)."""
    e = os.environ if env is None else env
    path = (e.get(ENV_SOCKET) or "").strip()
    if not path:
        return None, ""
    if not os.path.isabs(path):
        return None, f"{ENV_SOCKET} must be an absolute path"
    model = (e.get(ENV_MODEL) or "500m").strip().lower()
    if model not in MODELS:
        return None, f"{ENV_MODEL} must be one of {', '.join(MODELS)}"
    try:
        timeout = float((e.get(ENV_TIMEOUT) or "60").strip())
        pages = int((e.get(ENV_PAGES) or "20").strip())
    except ValueError:
        return None, f"{ENV_TIMEOUT} and {ENV_PAGES} must be numbers"
    if not (math.isfinite(timeout) and 1 <= timeout <= 600 and 1 <= pages <= 100):
        return None, f"{ENV_TIMEOUT} must be 1 to 600 seconds and {ENV_PAGES} 1 to 100 pages"
    why = _socket_problem(path)
    if why:
        return None, why
    return ScanWorker(path, model, timeout, pages), ""


def _socket_problem(path: str) -> str:
    """Why this socket may not be used, or "". A socket another user owns, or in a directory another user may write, could be anyone's."""
    try:
        st = os.lstat(path)
    except OSError:
        return "the document worker's socket does not exist (is the worker running?)"
    if not stat.S_ISSOCK(st.st_mode):
        return "the document worker path is not a socket"
    uid = getattr(os, "getuid", lambda: None)()
    if uid is not None and st.st_uid != uid:
        return "the document worker's socket belongs to another user"
    try:
        d = os.stat(os.path.dirname(path))
    except OSError:
        return "the document worker's directory cannot be read"
    if uid is not None and (d.st_uid != uid or d.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        return "the document worker's directory may be written by another user"
    return ""


def read_pages(reader: Any, pages: List[int], worker: ScanWorker) -> Tuple[Dict[int, str], str, str]:
    """Send each page (1-based) of ``reader`` (a ``pypdf.PdfReader``) to the worker, up to its page cap. Returns
    ``({page: text}, parser, status)``: the pages it read, the worker's parser identity, and ``ok`` or why pages stayed unread
    (``client_unavailable`` without Context Runtime 0.7.5, or the worker's own reason: ``unavailable``, ``busy``, ``timeout``, ...)."""
    try:
        from context_runtime.ingest.docling import Worker
        import pypdf
    except Exception:                                          # noqa: BLE001 - an older Context Runtime, or none: the pages stay unread
        return {}, "", "client_unavailable"
    try:
        client = Worker(worker.socket, model=worker.model, timeout=worker.timeout)
    except ValueError:
        return {}, "", "invalid_settings"
    got: Dict[int, str] = {}
    parser, status = "", "ok"
    for page in pages[: worker.max_pages]:
        buf = io.BytesIO()
        try:
            w = pypdf.PdfWriter()
            w.add_page(reader.pages[page - 1])
            w.write(buf)
        except Exception:                                      # noqa: BLE001 - a page that cannot be cut out stays unread
            status = "page_unreadable"
            continue
        conv = client.convert(buf.getvalue())
        if conv.status != "ok":
            status = conv.status
            if conv.status in ("unavailable", "timeout"):    # the worker is gone or stuck: do not wait on it for every remaining page
                break
            continue
        text = (conv.text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if text:
            got[page] = text
            parser = parser or conv.parser
    if len(pages) > worker.max_pages and status == "ok":
        status = "page_cap"
    return got, parser, status
