"""What this installed build can actually do with documents, reported by itself (so a qualification run on each OS reads it from the build, not from the source).

``engine``  the full-text engine a new index uses: ``fts5`` (SQLite's, compiled into this interpreter) or ``python-bm25`` (the same API, pure Python).
``pdf``     whether PDF text extraction is bundled (``pypdf`` imports). ``docx`` is always the standard library.
``isolated`` how extraction is isolated: ``child-process`` (a short-lived child of this program, with a time and size limit).
``extraction`` the process-wide limits (extraction_guard.py): concurrent children, kill ledger, memory enforcement on this OS, counters, and what the
            last child reported about its own limits (Linux ``applied.rlimit_as``; Windows ``job_active``).
"""
from __future__ import annotations

from typing import Any, Dict


def report() -> Dict[str, Any]:
    from .fts_store import fts5_available
    try:
        import pypdf  # noqa: F401
        pdf, version = True, getattr(pypdf, "__version__", "")
    except Exception:  # noqa: BLE001
        pdf, version = False, ""
    from .extract import Limits
    from .extraction_guard import diagnostics
    return {"engine": "fts5" if fts5_available() else "python-bm25", "pdf": pdf, "pypdf": version, "docx": True, "isolated": "child-process",
            "extraction": diagnostics(memory_cap_bytes=Limits().max_child_memory_bytes)}
