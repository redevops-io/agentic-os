"""Live Context-Runtime / RAG indexer binding.

The file/cloud source connectors take an :class:`~agentic_os.sources.Indexer` seam; until now a
:class:`~agentic_os.sources.CountingIndexer` stood in. This binds a **real** indexer +
retriever over ``redevops-rag`` (hybrid BM25 + embeddings + RRF over DuckDB), so *content*
evidence from files/drives becomes real retrieval — the complement to Postgres's scoped-SQL
query evidence. It is the **materialization** half of the connectivity-vs-materialization split:
the connector observes/scopes a source; this decides how its content is indexed and retrieved.

:class:`RagIndexer` implements the ``Indexer`` seam (``index`` returns the chunk count) *and*
adds :meth:`RagIndexer.retrieve` → :class:`~agentic_os.sources_postgres.RetrievedEvidence`
(one ``EvidenceRef`` per hit, ``kind="chunk"``, the snippet as its summary) — the same query-
evidence shape Postgres produces, so a Mission consumes DB rows and file chunks uniformly.

``redevops-rag`` is a **lazy, optional** dependency (``pip install 'agentic-os[rag]'`` — it pulls
sentence-transformers). Tests drive a fake store; production uses :func:`default_rag`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

from .sources import EvidenceRef, IndexReport
from .sources_postgres import RetrievedEvidence


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class RagStore:  # Protocol-ish: any object with these two methods (redevops_rag.RAG shape)
    """``index`` returns ``{"files": n, "chunks": n}``; a store MAY add ``"skipped": [{"file", "reason"}]`` (and ``skipped_by_reason`` /
    ``skipped_total``) and offer ``index_files(root, paths)`` to index exactly the files the source's grant allows. A hit is a dict with
    ``filename`` and ``text`` and MAY carry ``path``, ``page``, ``line_start``, ``line_end`` and a score, which become the citation."""

    def index(self, path: str) -> Dict[str, Any]: ...
    def search(self, query: str, k: int = 8) -> List[Dict[str, Any]]: ...


def default_rag(db_path: str) -> RagStore:  # pragma: no cover — needs the model + the extra
    """The live store: a ``redevops_rag.RAG`` (hybrid BM25 + embeddings over DuckDB at
    ``db_path``). Lazily imported so the base install carries no ML dependency."""
    try:
        from redevops_rag import RAG  # type: ignore
    except ImportError as e:
        raise ImportError("the live RAG indexer needs: pip install 'agentic-os[rag]'") from e
    return RAG(db_path=db_path)


RagFactory = Callable[[str], RagStore]


@dataclass
class RagIndexer:
    """A real :class:`~agentic_os.sources.Indexer` backed by redevops-rag. One index per source
    (a DuckDB file under ``db_dir``), created on demand and reused for retrieval."""

    db_dir: str = field(default_factory=lambda: os.path.join(os.getcwd(), ".rag"))
    rag_factory: RagFactory = default_rag
    db_suffix: str = ".duckdb"                                     # the index file's extension (a SQLite store says ``.sqlite``)
    clock: Callable[[], str] = _now
    #: Asked before a retrieval and again before its result is returned: ``authorize(project_id, source_id)`` raises when the source is not
    #: registered for the caller (the desktop authority binds ``authorize_current``, agentic_os/desktop_sources.py). It may return an object
    #: with ``check()``, which is then called for the second ask (so a source removed and registered again in between is not the same one).
    authorize: Optional[Callable[[str, str], Any]] = None
    _stores: Dict[tuple, RagStore] = field(default_factory=dict)
    _dropped: set = field(default_factory=set)
    #: two requests for the same source must get the SAME store (two stores would be two connections to one file, each running its own pass)
    _store_lock: Any = field(default_factory=threading.RLock, repr=False, compare=False)

    def _dir(self) -> str:
        """The directory the index files live in (a subclass may create it lazily)."""
        return self.db_dir

    def _path(self, project_id: str, source_id: str) -> str:
        """The index file of ONE (project, source), injective and always inside `db_dir`. Ordinary ids (lower-case letters, digits, `.` and `-`, no `_`) keep the historical name `<project>_<source>.duckdb`, which
        cannot collide because neither id can contain the `_` that separates them, so existing indexes still resolve. Anything else (an underscore, a colon, a slash, `..`, a space) gets a name made of a
        digest of the exact pair, so two different pairs never share a file and no id can reach outside the directory."""
        for label, v in (("project", project_id), ("source", source_id)):
            if not isinstance(v, str) or not v.strip():
                raise ValueError(f"a {label} id is needed to open an index")
        plain = re.compile(r"^[a-z0-9][a-z0-9.-]*$")           # lower case only: `ACME_b` and `acme_b` are one file on a case-insensitive filesystem (macOS, Windows)
        if plain.match(project_id) and plain.match(source_id):
            name = f"{project_id}_{source_id}{self.db_suffix}"
        else:
            name = "x-" + hashlib.sha256(json.dumps([project_id, source_id]).encode()).hexdigest()[:32] + self.db_suffix
        path = os.path.abspath(os.path.join(self._dir(), name))
        if os.path.dirname(path) != os.path.abspath(self._dir()):
            raise ValueError("the index path escapes the index directory")
        return path

    def _store(self, project_id: str, source_id: str) -> RagStore:
        key = (project_id, source_id)                                  # the pair itself: "a:b"+"c" and "a"+"b:c" are different stores
        with self._store_lock:
            if key in self._dropped:
                raise PermissionError("the index of this source was dropped")
            if key not in self._stores:
                os.makedirs(self._dir(), exist_ok=True)
                self._stores[key] = self.rag_factory(self._path(project_id, source_id))
            return self._stores[key]

    # ── Indexer seam ────────────────────────────────────────────────────────────
    def index(self, project_id: str, source_id: str, paths: Sequence[str]) -> int:
        """Index the source's content and return the chunk count (see :meth:`index_report` for what was left out and why)."""
        return self.index_report(project_id, source_id, paths).chunks

    def index_report(self, project_id: str, source_id: str, paths: Sequence[str], unreadable: Sequence[str] = ()) -> IndexReport:
        """Index the source's content. A store that offers ``index_files`` indexes exactly ``paths`` (so the source's grant decides); any
        other (``redevops_rag`` indexes a folder) gets the common root of the eligible files. ``unreadable``: the folders and files of the
        source this process was refused; they are reported as not read (``unreadable``), as an unreadable document is."""
        with self._store_lock:
            self._dropped.discard((project_id, source_id))             # indexing (again) is a new registration's own content
        paths = [p for p in paths if p]
        if not paths:
            return IndexReport()
        root = os.path.commonpath([os.path.abspath(p) for p in paths])
        if not os.path.isdir(root):
            root = os.path.dirname(root)
        store = self._store(project_id, source_id)
        index_files = getattr(store, "index_files", None)
        before = None
        if unreadable and callable(index_files):
            from agentic_os.knowledge.fts_store import _Skips
            before = _Skips()
            for u in unreadable:
                rel = os.path.relpath(os.path.abspath(u), root).replace(os.sep, "/")
                before.add(rel + ("/" if not os.path.splitext(rel)[1] else ""), "unreadable")
        if before is not None:
            stats = index_files(root, list(paths), before)
        else:
            stats = index_files(root, list(paths)) if callable(index_files) else store.index(root)
        reasons = dict(stats.get("skipped_by_reason") or {})
        if not reasons:
            for item in stats.get("skipped") or []:
                reasons[item.get("reason", "unknown")] = reasons.get(item.get("reason", "unknown"), 0) + 1
        skipped = int(stats.get("skipped_total") or sum(reasons.values()))
        quiet = {"unsupported_type", "excluded", "symlink"}           # the person did not ask for these to be read: not listed one by one
        docs = [{k: str(v) for k, v in item.items() if k in ("file", "reason", "detail")} for item in (stats.get("skipped") or [])
                if isinstance(item, dict) and item.get("reason") not in quiet][:MAX_SKIPPED_DOCUMENTS]
        return IndexReport(files=int(stats.get("files", 0) or 0), chunks=int(stats.get("chunks", 0) or 0), skipped=skipped,
                           skipped_reasons=reasons, skipped_detail=dict(stats.get("skipped_by_detail") or {}), skipped_documents=tuple(docs),
                           children_killed=int(stats.get("extraction_children_killed") or 0), joined_running_pass=bool(stats.get("joined_running_pass")),
                           partially_read=tuple(_partial(stats.get("partially_read"))), document_worker=_worker(stats.get("document_worker")))

    def drop(self, project_id: str, source_id: str) -> None:
        """Forget the source's index: close the store, delete its database file (and its journal / write-ahead files), and refuse any later use
        of the key until it is indexed again."""
        key = (project_id, source_id)
        with self._store_lock:
            self._dropped.add(key)
            store = self._stores.pop(key, None)
        closer = getattr(store, "drop", None) or getattr(store, "close", None)
        if callable(closer):
            closer()
        base = self._path(project_id, source_id)
        for path in (base, base + ".wal", base + "-wal", base + "-shm", base + "-journal"):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass

    def facts_of(self, project_id: str, source_id: str) -> Any:
        """The contract facts (agentic_os/knowledge/facts.py ``FactsIndex``) of an indexed source, or None (never indexed, dropped, or a
        store without facts). Never creates a store."""
        with self._store_lock:
            if (project_id, source_id) in self._dropped:
                return None
            store = self._stores.get((project_id, source_id))
        return getattr(store, "facts", None) if store is not None else None

    # ── retrieval → query evidence (same shape as Postgres) ───────────────────────
    def retrieve(self, project_id: str, source_id: str, query: str, *, k: int = 5) -> RetrievedEvidence:
        """Retrieve content evidence for a query — one EvidenceRef per hit (``kind="chunk"``),
        the snippet as its summary. The materialised counterpart to Postgres's SQL evidence."""
        lease = self.authorize(project_id, source_id) if self.authorize is not None else None
        hits = self._store(project_id, source_id).search(query, k=k) or []
        if self.authorize is not None:                                 # a Remove or sign-out that landed during the search: the hits are discarded
            if lease is not None and hasattr(lease, "check"):
                lease.check()
            else:
                self.authorize(project_id, source_id)
        refs = tuple(
            EvidenceRef(source_id=source_id, ref=f"rag:{source_id}:{h.get('path') or h.get('filename', '?')}#{i}",
                        kind="chunk", summary=_snippet(h.get("text", "")), locator=_locator(h), passage=(h.get("text") or "")[:PASSAGE_MAX],
                        file_chunks=int(h.get("file_chunks") or 0), doc_path=str(h.get("path") or ""),
                        char_start=_int(h.get("char_start")), char_end=_int(h.get("char_end")))
            for i, h in enumerate(hits)
        )
        return RetrievedEvidence(source_id=source_id, table=source_id, query=query,
                                 record_count=len(refs), observed_at=self.clock(), refs=refs)


def _int(v: Any) -> int:
    try:
        return int(v) if v is not None else -1
    except (TypeError, ValueError):
        return -1


def _snippet(text: str, n: int = 90) -> str:
    t = " ".join((text or "").split())
    return t[:n] + ("…" if len(t) > n else "")


PASSAGE_MAX = 1200
MAX_SKIPPED_DOCUMENTS = 50


def _partial(items: Any) -> List[Dict[str, Any]]:
    """The store's ``partially_read`` list, kept only in its exact shape (a store is not trusted to send more)."""
    out: List[Dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("file"), str):
            continue
        pages = [p for p in item.get("unread_pages") or [] if isinstance(p, int) and not isinstance(p, bool) and p > 0][:50]
        count = item.get("unread_page_count")
        out.append({"file": item["file"], "unread_pages": pages,
                    "unread_page_count": count if isinstance(count, int) and not isinstance(count, bool) else len(pages)})
        if len(out) >= MAX_SKIPPED_DOCUMENTS:
            break
    return out


def _worker(d: Any) -> Dict[str, Any]:
    """The store's ``document_worker`` summary, kept only in its exact shape."""
    if not isinstance(d, dict):
        return {}
    outcomes = d.get("outcomes") if isinstance(d.get("outcomes"), dict) else {}
    return {"configured": bool(d.get("configured")), "problem": str(d.get("problem") or "")[:200],
            "pages_read": int(d.get("pages_read") or 0) if isinstance(d.get("pages_read"), int) else 0,
            "outcomes": {str(k)[:64]: int(v) for k, v in outcomes.items() if isinstance(v, int)}}


def _locator(hit: Dict[str, Any]) -> str:
    """Where a hit comes from: ``report.pdf p.2``, ``pricing-rules.md:3-5`` (lines), or just the file name."""
    name = hit.get("path") or hit.get("filename") or ""
    if not name:
        return ""
    if hit.get("page"):
        return f"{name} p.{hit['page']}"
    first, last = hit.get("line_start"), hit.get("line_end")
    if first:
        return f"{name}:{first}" if not last or last == first else f"{name}:{first}-{last}"
    return str(name)
