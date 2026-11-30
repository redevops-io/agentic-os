"""The desktop's default indexer: ``RagIndexer`` over per-source local full-text stores in a private, temporary, per-process directory.

Registrations are session-scoped and nonpersistent (agentic_os/desktop_sources.py), so what is indexed from them must not outlive them:
the directory is created on first use with ``tempfile.mkdtemp`` (mode 0700, unpredictable name), each source's database is deleted when
its registration is revoked (``drop``), and the whole directory is removed on ``close()`` and, as a last resort, at interpreter exit.
"""
from __future__ import annotations

import atexit
import shutil
import tempfile
import threading
import weakref
from typing import Any, Optional

from ..sources_rag import RagIndexer
from .fts_store import fts_factory


class LocalKnowledgeIndexer(RagIndexer):
    def __init__(self, **kw: Any) -> None:
        super().__init__(db_dir="", rag_factory=fts_factory, db_suffix=".sqlite", **kw)
        self._tmp: Optional[str] = None
        self._tmp_lock = threading.Lock()

    def _dir(self) -> str:
        with self._tmp_lock:
            if self._tmp is None:
                self._tmp = tempfile.mkdtemp(prefix="aos-knowledge-")          # 0700 on POSIX; a private directory of the user's temp area
                atexit.register(_remove_ref, weakref.ref(self))
            return self._tmp

    def drop(self, project_id: str, source_id: str) -> None:
        if self._tmp is None:                                                 # nothing was ever indexed here: do not make a directory just to empty it
            self._dropped.add((project_id, source_id))
            self._stores.pop((project_id, source_id), None)
            return
        super().drop(project_id, source_id)

    @property
    def directory(self) -> Optional[str]:
        """The index directory if it has been created (for tests and diagnostics)."""
        return self._tmp

    def close(self) -> None:
        """Delete every index and the directory. The indexer stays usable (a later use makes a new directory)."""
        for key in list(self._stores):
            try:
                self.drop(*key)
            except Exception:                                                 # noqa: BLE001 - keep going: the directory removal below is the backstop
                pass
        with self._tmp_lock:
            tmp, self._tmp = self._tmp, None
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def _remove_ref(ref: "weakref.ReferenceType") -> None:
    obj = ref()
    if obj is not None:
        obj.close()
