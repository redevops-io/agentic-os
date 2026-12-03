"""What this installed build can actually do with documents, reported by itself (so a qualification run on each OS reads it from the build, not from the source).

``engine``  the full-text engine a new index uses: ``fts5`` (SQLite's, compiled into this interpreter) or ``python-bm25`` (the same API, pure Python).
``pdf``     whether PDF text extraction is bundled (``pypdf`` imports). ``docx`` is always the standard library.
``isolated`` how extraction is isolated: ``child-process`` (a short-lived child of this program, with a time and size limit).
``extraction`` the process-wide limits (extraction_guard.py): concurrent children, kill ledger, memory enforcement on this OS, counters, and what the
            last child reported about its own limits (Linux ``applied.rlimit_as``; Windows ``job_active``).

The first call has to import this package, ``pypdf`` and (through it) ``cryptography``: on Windows, from a freshly extracted one-file build, that first
load can take many seconds (F-2). The part of the answer that cannot change while the program runs (``engine``, ``pdf``, ``pypdf``) is therefore computed
ONCE, by really importing and really probing, under a lock: a call made while that is in progress waits for it and gets the measured answer, never a
default. ``start_warm()`` does that work in a thread at service start, so the person's first request does not pay for it. ``extraction`` is read at
every call.
"""
from __future__ import annotations

import sys
import threading
import time
from typing import Any, Dict, Optional, Tuple

# the static facts as ``(engine, pdf, pypdf version)``; None until something has really measured them
_static_memo: Optional[Tuple[str, bool, str]] = None
_static_lock = threading.Lock()


def _import_pypdf() -> Tuple[bool, str]:
    try:
        import pypdf  # noqa: F401
        return True, getattr(pypdf, "__version__", "")
    except Exception:  # noqa: BLE001
        return False, ""


def static() -> Tuple[str, bool, str]:
    """``(engine, pdf, pypdf version)`` of this build, measured by doing the import and the probe (once; a concurrent first call waits for it).

    A failed ``pypdf`` import is NOT remembered: the next call tries again and says what it finds, as it always did.
    """
    global _static_memo
    memo = _static_memo
    if memo is not None:
        return memo
    with _static_lock:
        if _static_memo is not None:
            return _static_memo
        from .fts_store import fts5_available
        engine = "fts5" if fts5_available() else "python-bm25"
        pdf, version = _import_pypdf()
        got = (engine, pdf, version)
        if pdf:
            _static_memo = got
        return got


def report() -> Dict[str, Any]:
    engine, pdf, version = static()
    from .extract import Limits
    from .extraction_guard import diagnostics
    return {"engine": engine, "pdf": pdf, "pypdf": version, "docx": True, "isolated": "child-process",
            "extraction": diagnostics(memory_cap_bytes=Limits().max_child_memory_bytes)}


class Warmup:
    """A running (or finished) first-use load of the knowledge package; ``wait`` is bounded and never raises."""

    def __init__(self) -> None:
        self.seconds: Optional[float] = None
        self.error: str = ""
        self._thread = threading.Thread(target=self._run, name="knowledge-warmup", daemon=True)

    def _run(self) -> None:
        t0 = time.perf_counter()
        try:
            engine, pdf, _version = static()
            from . import extract, extraction_guard  # noqa: F401 -- report() needs them as well
            self.seconds = round(time.perf_counter() - t0, 2)
            line = f"knowledge warm-up: engine={engine} pdf={pdf} {self.seconds} s"
        except Exception as e:  # noqa: BLE001 -- logged; the first request repeats the work and reports the truth (or raises the same error)
            self.seconds = round(time.perf_counter() - t0, 2)
            self.error = f"{type(e).__name__}: {e}"[:200]
            line = f"knowledge warm-up failed after {self.seconds} s ({self.error}); the first request will try again"
        try:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        except Exception:  # noqa: BLE001 -- no stderr (a windowed build) is not a reason to fail
            pass

    def start(self) -> "Warmup":
        self._thread.start()
        return self

    @property
    def done(self) -> bool:
        return not self._thread.is_alive()

    def wait(self, cap_s: float) -> bool:
        """Wait at most ``cap_s`` seconds; True when the load has finished (successfully or not). A load that outlives the cap keeps running."""
        self._thread.join(max(0.0, cap_s))
        return self.done


def start_warm() -> Warmup:
    return Warmup().start()
