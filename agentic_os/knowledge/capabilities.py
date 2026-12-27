"""What this installed build can actually do with documents, reported by itself (so a qualification run on each OS reads it from the build, not from the source).

``engine``  the full-text engine a new index uses: ``fts5`` (SQLite's, compiled into this interpreter) or ``python-bm25`` (the same API, pure Python).
``pdf``     whether PDF text extraction is bundled (``pypdf`` is present; it is not imported here, see ``_pypdf_present``). ``docx`` is always the standard library.
``isolated`` how extraction is isolated: ``child-process`` (a short-lived child of this program, with a time and size limit).
``extraction`` the process-wide limits (extraction_guard.py): concurrent children, kill ledger, memory enforcement on this OS, counters, and what the
            last child reported about its own limits (Linux ``applied.rlimit_as``; Windows ``job_active``).
"""
from __future__ import annotations

from typing import Any, Dict


def _pypdf_present() -> tuple:
    """(bundled, version) of pypdf WITHOUT importing it. Importing pypdf loads ``cryptography`` and its native OpenSSL libraries; on Windows the first
    load of those can take 15 s or more (black-box B03 on build 399fd4c1: the first /api/context/state answered in about 17 s, later calls in 0.3 s), and
    the Context view waited on it. The extraction step imports pypdf when it reads a PDF (extract.py); this report only says whether it is bundled."""
    import sys
    mod = sys.modules.get("pypdf")
    if mod is not None:                                       # already imported in this process (or set to None to say it is absent)
        return True, str(getattr(mod, "__version__", "") or "")
    if "pypdf" in sys.modules:
        return False, ""
    import importlib.util
    try:
        if importlib.util.find_spec("pypdf") is None:
            return False, ""
    except (ImportError, ValueError):
        return False, ""
    try:
        from importlib.metadata import PackageNotFoundError, version
        try:
            return True, version("pypdf")
        except PackageNotFoundError:                          # a frozen build may carry the package without its metadata
            return True, ""
    except Exception:  # noqa: BLE001
        return True, ""


def report() -> Dict[str, Any]:
    from .fts_store import fts5_available
    pdf, version = _pypdf_present()
    from .extract import Limits
    from .extraction_guard import diagnostics
    return {"engine": "fts5" if fts5_available() else "python-bm25", "pdf": pdf, "pypdf": version, "docx": True, "isolated": "child-process",
            "extraction": diagnostics(memory_cap_bytes=Limits().max_child_memory_bytes)}
