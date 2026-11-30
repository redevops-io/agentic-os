"""Graphs derived from documents the person registered: ``session_document`` scope, ONE store per registration, in a private temporary directory.

This is the other half of "two graphs, never one": a graph here is a derivative of a registered folder and has exactly the lifetime of the search index next to
it (``local_indexer``). Removing the folder, signing out, the session expiring, the app closing or restarting removes it; ``DesktopSources._drop_derived``
calls :meth:`SessionGraphs.drop` at the same moment and with the same answer vocabulary (``dropped`` / ``drop_failed`` / ``none``). It lives in a different
directory from the person's relationship memory, under a different scope kind, and neither code path can reach the other.

No extractor writes into these graphs yet: this slice supplies the store, the lifecycle and the revocation hook, tested with fixtures. Wiring an extractor in
is the next step and does not change the lifecycle.
"""
from __future__ import annotations

import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from agentic_os.user_context.relationships import provider as _prov

TENANT = "local"


class SessionGraphs:
    def __init__(self, directory: "str | Path | None" = None, *, clock: Optional[Callable[[], Any]] = None):
        self._given = Path(str(directory)) if directory is not None else None
        self._tmp: Optional[str] = None
        self._clock = clock
        self._provider: Any = None
        self._lock = threading.Lock()

    @property
    def directory(self) -> Optional[Path]:
        return Path(self._tmp) if self._tmp else self._given

    def available(self) -> Tuple[bool, str]:
        try:
            _prov.load()
            return True, ""
        except _prov.MemoryUnavailable as e:
            return False, str(e)

    def _p(self):
        with self._lock:
            if self._provider is None:
                if self._given is None:
                    self._tmp = tempfile.mkdtemp(prefix="aos-session-graphs-")        # 0700, unpredictable name, in the user's temporary area
                g = _prov.load()
                self._provider = _prov.make(self.directory, g.Vocabulary.core(), self._clock)
            return self._provider

    def scope(self, project: str, source_id: str):
        g = _prov.load()
        return g.GraphScope(TENANT, g.ScopeKind.SESSION_DOCUMENT, registration_id=f"{project}:{source_id}")

    def open(self, project: str, source_id: str):
        """(provider, scope) for this registration's graph, created on first use."""
        p, scope = self._p(), self.scope(project, source_id)
        p.open_scope(scope)
        return p, scope

    def drop(self, project: str, source_id: str) -> str:
        """``dropped``, ``drop_failed`` or ``none``. Never raises: a failure here must not undo a revocation (access is already gone)."""
        if self._provider is None:
            return "none"
        try:
            g = _prov.load()
            res = self._provider.drop(self.scope(project, source_id))
            return {g.DropStatus.DROPPED: "dropped", g.DropStatus.NONE: "none"}.get(res.status, "drop_failed")
        except Exception:                                                    # noqa: BLE001
            return "drop_failed"

    def close(self) -> None:
        """The app is closing: every graph goes with its private directory."""
        if self._provider is not None:
            try:
                self._provider.close()
            except Exception:                                                # noqa: BLE001
                pass
            self._provider = None
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None
