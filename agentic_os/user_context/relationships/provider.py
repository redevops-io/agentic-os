"""The graph provider, loaded lazily, and the few operations the person needs that the graph port does not have.

The port (``runtime_contracts.graph.GraphProvider``) can write, traverse, explain, export, import, expire and drop a scope. It cannot LIST what a scope
holds, delete ONE edge or a time range, or change a scope's retention: a person who owns a memory needs all three. Until those are in the contracts
(backlog), this module adds them on top of the SQLite provider, using only its documented tables and its own read and write connections. Every statement
here is built from constants; every value is a bound parameter.

Nothing in the app imports ``runtime_contracts.graph`` at module level. When the package, the SQLite provider or its internals are not what this
code expects, ``load()`` raises :class:`MemoryUnavailable` with a sentence a person can read, and the feature reports "unavailable"; nothing else breaks.
"""
from __future__ import annotations

import os
import re
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple


class MemoryUnavailable(RuntimeError):
    """The graph store cannot be used in this installation. The message says why, in words a person can read."""


_API: Optional[SimpleNamespace] = None
_LOCK = threading.Lock()
_NEEDED_INTERNALS = ("_reading", "_writing", "_cutoff", "_bump", "_rollback", "_path", "_prefix", "_handle")


def load() -> SimpleNamespace:
    """The graph symbols this feature uses, imported once. Raises :class:`MemoryUnavailable`."""
    global _API
    if _API is not None:
        return _API
    with _LOCK:
        if _API is not None:
            return _API
        try:
            from runtime_contracts.canonical import content_hash
            from runtime_contracts.graph import (CoverageRecord, CoverageStatus, DeletionSemantics, Direction, DropStatus, Edge, EvidenceSpan, Extractor,
                                                 ExtractorKind, GraphHit, GraphPack, GraphScope, ItemStatus, Node, Provenance, Retention, ScopeKind,
                                                 TraversalRequest, Vocabulary, quote_hash)
            from runtime_contracts.graph import errors as graph_errors
            from runtime_contracts.graph._util import format_ts, normalize_ts, parse_ts
            from runtime_contracts.graph.sqlite_provider import SqliteGraphProvider, _edge_from_row, _EDGE_COLUMNS, _us
        except ImportError:
            raise MemoryUnavailable("This build has no graph store (the graph part of runtime-contracts is not installed), so relationship memory is not available.") from None
        missing = [n for n in _NEEDED_INTERNALS if not hasattr(SqliteGraphProvider, n)]
        if missing:
            raise MemoryUnavailable("The graph store in this build is not the version relationship memory was written for, so it is not available.")
        _API = SimpleNamespace(
            content_hash=content_hash, CoverageRecord=CoverageRecord, CoverageStatus=CoverageStatus, DeletionSemantics=DeletionSemantics, Direction=Direction,
            DropStatus=DropStatus, Edge=Edge, EvidenceSpan=EvidenceSpan, Extractor=Extractor, ExtractorKind=ExtractorKind, GraphHit=GraphHit, GraphPack=GraphPack,
            GraphScope=GraphScope, ItemStatus=ItemStatus, Node=Node, Provenance=Provenance, Retention=Retention, ScopeKind=ScopeKind,
            TraversalRequest=TraversalRequest, Vocabulary=Vocabulary, quote_hash=quote_hash, errors=graph_errors, format_ts=format_ts,
            normalize_ts=normalize_ts, parse_ts=parse_ts, SqliteGraphProvider=SqliteGraphProvider, _edge_from_row=_edge_from_row, _EDGE_COLUMNS=_EDGE_COLUMNS, us=_us)
        _API.Extended = _build_extended(_API)
        return _API


def provider_of_source(source_id: str) -> Tuple[str, str]:
    """(provider, binding) of a source id ``<kind>:<provider>[#<binding>]/<id>``; ("local", "") when it names none."""
    rest = source_id.split(":", 1)[1] if ":" in source_id else source_id
    head = rest.split("/", 1)[0] if "/" in rest else "local"
    prov, _, binding = head.partition("#")
    return prov or "local", binding


def evidence_source_of(source_id: str) -> str:
    """The registered document source an ``evidence:<provider>[#<binding>]/<source id>[~interaction]`` source id was derived from ("" for any other kind)."""
    if not source_id.startswith("evidence:") or "/" not in source_id:
        return ""
    return re.sub(r"~[0-9a-f]{16}\.[a-z][a-z0-9_-]{0,40}\.[a-z][a-z0-9_-]{0,40}$", "", source_id.split("/", 1)[1])


_INTERACTION = re.compile(r"~([0-9a-f]{16})\.([a-z][a-z0-9_-]{0,40})\.([a-z][a-z0-9_-]{0,40})$")


def interaction_of_source(source_id: str) -> Optional[Tuple[str, str, str]]:
    """(subject digest, channel, purpose) when the source came from an interaction with a person, else None. The subject is stored only as a digest."""
    m = _INTERACTION.search(source_id)
    return (m.group(1), m.group(2), m.group(3)) if m else None


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _build_extended(g: SimpleNamespace):
    Base = g.SqliteGraphProvider

    class ExtendedSqliteProvider(Base):          # type: ignore[valid-type, misc]
        """The SQLite graph provider plus list, selective delete, retention change and a remnants scan."""

        # ── reading: what is in a scope ──────────────────────────────────────────────────────────────────
        def list_edges(self, scope, *, relation_types: Sequence[str] = (), source_id: str = "", status: str = "", text: str = "", recorded_from_us: Optional[int] = None,
                       recorded_to_us: Optional[int] = None, limit: int = 100, offset: int = 0) -> Tuple[List[Tuple[Any, str, str]], int]:
            """(rows, total): ``rows`` are (edge, source label, target label), newest first; expired items are not listed. Bounded: ``limit`` is at most 500."""
            limit, offset = max(1, min(int(limit), 500)), max(0, int(offset))
            names = [self._vocab.resolve(t).name for t in relation_types]
            where, args = ["e.recorded_us > :cutoff"], {}
            import json as _json
            if names:
                where.append("e.relation_type IN (SELECT value FROM json_each(:types))")
                args["types"] = _json.dumps(names)
            if source_id:
                where.append("e.source_id = :sid")
                args["sid"] = source_id
            if status in ("active", "disabled"):
                where.append("e.status = :status")
                args["status"] = status
            if recorded_from_us is not None:
                where.append("e.recorded_us >= :rfrom")
                args["rfrom"] = int(recorded_from_us)
            if recorded_to_us is not None:
                where.append("e.recorded_us < :rto")
                args["rto"] = int(recorded_to_us)
            if text:
                where.append("(e.src LIKE :q ESCAPE '\\' OR e.dst LIKE :q ESCAPE '\\' OR COALESCE(ns.label, '') LIKE :q ESCAPE '\\' OR COALESCE(nd.label, '') LIKE :q ESCAPE '\\')")
                args["q"] = _like(text[:200])
            frm = "FROM edges e LEFT JOIN nodes ns ON ns.ref = e.src LEFT JOIN nodes nd ON nd.ref = e.dst WHERE " + " AND ".join(where)
            cols = ", ".join("e." + c.strip() for c in g._EDGE_COLUMNS.split(","))
            with self._reading(scope) as (h, conn):
                args["cutoff"] = self._cutoff(h, self._clock())
                total = conn.execute("SELECT COUNT(*) " + frm, args).fetchone()[0]
                rows = conn.execute(f"SELECT {cols}, COALESCE(ns.label, ''), COALESCE(nd.label, '') " + frm + " ORDER BY e.recorded_us DESC, e.id LIMIT :limit OFFSET :offset",
                                    {**args, "limit": limit, "offset": offset}).fetchall()
                return [(g._edge_from_row(r[:18], h.scope), r[18], r[19]) for r in rows], int(total)

        def evidence_sources(self, scope) -> List[str]:
            """Distinct registered document sources the not-imported evidence items of this scope were derived from."""
            with self._reading(scope) as (h, conn):
                return sorted({evidence_source_of(r[0]) for r in conn.execute("SELECT DISTINCT source_id FROM edges WHERE imported_from = '' AND source_id LIKE 'evidence:%'")} - {""})

        def source_ids(self, scope) -> List[str]:
            with self._reading(scope) as (h, conn):
                return [r[0] for r in conn.execute("SELECT DISTINCT source_id FROM edges WHERE recorded_us > ? ORDER BY 1", (self._cutoff(h, self._clock()),))]

        # ── writing: selective deletion, with nothing left behind ───────────────────────────────────────
        def delete_edges(self, scope, *, edge_ids: Sequence[str] = (), source_id: str = "", recorded_from_us: Optional[int] = None,
                         recorded_to_us: Optional[int] = None, locator: str = "", provider: str = "", provider_older_than_us: Optional[int] = None,
                         interaction: Optional[Tuple[str, str, str]] = None, document_source: str = "") -> Dict[str, Any]:
            """Delete the edges matching ONE selector (edge ids, a source, a time range, an evidence locator, or a provider's items older than an instant), then every node
            nothing refers to any more and every coverage record of a source with no edge left. Runs with ``secure_delete`` on and truncates the write-ahead log, like
            retention expiry. Expired-but-not-yet-purged items match too."""
            import json as _json
            selectors = [bool(edge_ids), bool(source_id), recorded_from_us is not None or recorded_to_us is not None, bool(locator), bool(provider), interaction is not None, bool(document_source)]
            if sum(selectors) != 1:
                raise ValueError("give exactly one selector: edge ids, a source, a time range, a locator or a provider")
            with self._writing(scope) as (h, conn):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if edge_ids:
                        ids = [r[0] for r in conn.execute("SELECT id FROM edges WHERE id IN (SELECT value FROM json_each(?))", (_json.dumps(list(edge_ids)),))]
                    elif source_id:
                        ids = [r[0] for r in conn.execute("SELECT id FROM edges WHERE source_id = ?", (source_id,))]
                    elif locator:
                        ids = [r[0] for r in conn.execute("SELECT id FROM edges WHERE locator = ?", (locator,))]
                    elif document_source:
                        # evidence items derived from this registered document source (not what the person imported and activated themselves)
                        ids = [r[0] for r in conn.execute("SELECT id, source_id FROM edges WHERE imported_from = '' AND source_id LIKE 'evidence:%'")
                               if evidence_source_of(r[1]) == document_source]
                    elif interaction is not None:
                        want = tuple(interaction)                                   # (subject digest, channel or "*", purpose or "*")
                        ids = []
                        for rid, sid in conn.execute("SELECT id, source_id FROM edges"):
                            got = interaction_of_source(sid)
                            if got and got[0] == want[0] and want[1] in ("*", got[1]) and want[2] in ("*", got[2]):
                                ids.append(rid)
                    elif provider:
                        cut = provider_older_than_us if provider_older_than_us is not None else (1 << 62)
                        ids = [r[0] for r in conn.execute("SELECT id, source_id FROM edges WHERE recorded_us <= ?", (cut,)) if provider_of_source(r[1])[0] == provider]
                    else:
                        lo = recorded_from_us if recorded_from_us is not None else -(1 << 62)
                        hi = recorded_to_us if recorded_to_us is not None else (1 << 62)
                        ids = [r[0] for r in conn.execute("SELECT id FROM edges WHERE recorded_us >= ? AND recorded_us < ?", (lo, hi))]
                    conn.executemany("DELETE FROM edges WHERE id = ?", [(i,) for i in ids])
                    orphans = conn.execute("SELECT ref, label FROM nodes WHERE ref NOT IN (SELECT src FROM edges) AND ref NOT IN (SELECT dst FROM edges)").fetchall()
                    conn.executemany("DELETE FROM nodes WHERE ref = ?", [(r[0],) for r in orphans])
                    cov = conn.execute("SELECT COUNT(*) FROM coverage WHERE source_id NOT IN (SELECT source_id FROM edges)").fetchone()[0]
                    conn.execute("DELETE FROM coverage WHERE source_id NOT IN (SELECT source_id FROM edges)")
                    if ids or orphans or cov:
                        self._bump(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    self._rollback(conn)
                    raise
                if ids or orphans or cov:
                    h.snapshot_cache = None
                    try:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                    except Exception:                      # noqa: BLE001
                        pass
                return {"edge_ids": tuple(ids), "node_refs": tuple(r[0] for r in orphans), "node_labels": tuple(r[1] for r in orphans if r[1]), "coverage": int(cov)}

        def touch_nodes(self, scope, refs: Sequence[str], recorded_at: str) -> int:
            """Move the recording time of existing nodes forward. A node several sources hang edges on (the person, a workflow, an application) is recorded once,
            when it first appears; without this it would expire at that first moment and take the newer edges with it (the provider removes an edge whose endpoint
            expired). An edge's own recording time is never touched, so an old edge still lapses on its own date."""
            import json as _json
            if not refs:
                return 0
            us = g.us(recorded_at)
            with self._writing(scope) as (h, conn):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    n = conn.execute("UPDATE nodes SET recorded_at = ?, recorded_us = ? WHERE recorded_us < ? AND ref IN (SELECT value FROM json_each(?))",
                                     (recorded_at, us, us, _json.dumps(list(refs)))).rowcount
                    if n:
                        self._bump(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    self._rollback(conn)
                    raise
                h.snapshot_cache = None
                return int(n)

        def purge_orphans(self, scope) -> int:
            """Remove nodes no edge refers to (after expiry has removed the edges that did), with the same secure deletion."""
            with self._writing(scope) as (h, conn):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    n = conn.execute("DELETE FROM nodes WHERE ref NOT IN (SELECT src FROM edges) AND ref NOT IN (SELECT dst FROM edges)").rowcount
                    gone = conn.execute("SELECT COUNT(*) FROM coverage WHERE source_id NOT IN (SELECT source_id FROM edges)").fetchone()[0]
                    conn.execute("DELETE FROM coverage WHERE source_id NOT IN (SELECT source_id FROM edges)")
                    if n or gone:
                        self._bump(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    self._rollback(conn)
                    raise
                if n or gone:
                    h.snapshot_cache = None
                    try:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                    except Exception:                      # noqa: BLE001
                        pass
                return int(n)

        def set_retention(self, scope, retention) -> None:
            """Change a scope's retention. Counted from each item's own recording time, so a shorter period hides (and the next ``expire`` removes) older items."""
            import json as _json
            with self._writing(scope) as (h, conn):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute("UPDATE meta SET value = ? WHERE key = 'retention'", (_json.dumps(retention.to_dict(), sort_keys=True),))
                    self._bump(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    self._rollback(conn)
                    raise
                h.retention = retention
                h.snapshot_cache = None

        def present_strings(self, scope) -> frozenset:
            """Texts the scope legitimately still holds (locators, labels, ids, refs), so a scan does not report text that a surviving row also has."""
            with self._reading(scope) as (h, conn):
                out = set()
                for sql in ("SELECT locator FROM edges", "SELECT id FROM edges", "SELECT label FROM nodes", "SELECT ref FROM nodes"):
                    out.update(r[0] for r in conn.execute(sql))
                return frozenset(out)

        def scan_for_remnants(self, scope, needles: Iterable[str]) -> Tuple[str, ...]:
            """Names of the scope's files (the database and its ``-wal``/``-shm``) that still contain any of ``needles`` as bytes. Empty means none do.
            A byte scan of the files this provider owns; it cannot see a file system's freed blocks, snapshots or backups."""
            wanted = [n.encode("utf-8") for n in needles if n and len(n) >= 4]
            found: List[str] = []
            base = self._path(scope)
            for suffix in ("", "-wal", "-shm", "-journal"):
                p = Path(str(base) + suffix)
                try:
                    data = p.read_bytes()
                except FileNotFoundError:
                    continue
                if any(n in data for n in wanted):
                    found.append(p.name)
            return tuple(found)

        def files_of(self, scope) -> Tuple[str, ...]:
            return self.remnants(scope)

    return ExtendedSqliteProvider


def make(directory: "str | os.PathLike[str]", vocabulary: Any, clock: Optional[Callable[[], datetime]] = None):
    """An extended SQLite provider over ``directory`` (created ``0700``)."""
    g = load()
    try:
        return g.Extended(directory, vocabulary=vocabulary, clock=clock)
    except Exception as e:                                   # noqa: BLE001
        raise MemoryUnavailable(f"The graph store could not be opened ({type(e).__name__}), so relationship memory is not available.") from None
