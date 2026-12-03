"""Search what a person registered, as the person or as an agent they connected, and say where every passage came from.

The index is the session-scoped one built when the folder was registered (``LocalKnowledgeIndexer``). Both entry points go through the indexer's own
``retrieve``, which asks the registration (lease and revocation) before the search and again before returning, so a source removed, signed out or expired
a moment ago yields nothing and no stale hit. The person reads as their own session. An agent has no session, so it reads each registration the person authorized
for it (``DesktopSourceAuthority.set_agent_sources``; none by default) AS the session that made it (``acting_as``): the same checks, no second authority, and the
same events that end the person's access end the agent's.

A hit must match at least two of the query's distinctive words (one, when the query has only one), so an ordinary question is not answered with whatever
file happened to contain "the".
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from agentic_os.desktop_sources import SourceRevoked, acting_as, current_session

from .fts_store import query_terms
from .units import matches_enough as _matches_enough

MAX_PASSAGES = 4
MAX_QUERY_CHARS = 500


@dataclass(frozen=True)
class Passage:
    n: int
    source_id: str
    source_name: str
    locator: str
    text: str
    file_chunks: int = 0          # how many sections the whole file has (0 = unknown)

    @property
    def file(self) -> str:
        """The file this passage is from: its locator without the line range or page."""
        return re.sub(r"(:\d+(-\d+)?| p\.\d+)$", "", self.locator or self.source_name)

    def public(self) -> Dict[str, Any]:
        d = {"n": self.n, "source": self.source_name, "source_id": self.source_id, "locator": self.locator, "passage": self.text}
        if self.file_chunks:
            d["file_sections"] = self.file_chunks
        return d


def _read(indexer: Any, session: Any, project_id: str, projection: Dict[str, Any], query: str, terms: List[str]) -> List[Dict[str, str]]:
    retrieve = getattr(indexer, "retrieve", None)
    if retrieve is None:
        return []
    out = []
    try:
        with acting_as(session):
            ev = retrieve(project_id, projection["source_id"], query, k=MAX_PASSAGES + 2)
    except SourceRevoked:
        return []
    for r in ev.refs:
        text = getattr(r, "passage", "") or getattr(r, "summary", "")
        if text and _matches_enough(terms, text):
            out.append({"source_id": projection["source_id"], "source": str(projection.get("name", "")), "locator": getattr(r, "locator", "") or "", "text": text,
                        "file_chunks": int(getattr(r, "file_chunks", 0) or 0)})
    return out


def _merge(per_source: List[List[Dict[str, str]]], k: int) -> List[Passage]:
    """Round-robin by rank so one large source does not crowd out the others; drop repeats."""
    out: List[Passage] = []
    seen = set()
    for rank in range(MAX_PASSAGES + 2):
        for rows in per_source:
            if rank < len(rows):
                r = rows[rank]
                key = (r["source_id"], r["locator"], r["text"][:80])
                if key not in seen and len(out) < k:
                    seen.add(key)
                    out.append(Passage(len(out) + 1, r["source_id"], r["source"], r["locator"], r["text"], r.get("file_chunks", 0)))
    return out


def search_as_person(authority: Any, project_id: str, query: str, *, k: int = MAX_PASSAGES) -> List[Passage]:
    """Passages from the CURRENT request's own session registrations (set by the local gate); nothing without one."""
    q = str(query or "")[:MAX_QUERY_CHARS]
    terms = query_terms(q)
    sess = current_session.get()
    if not terms or sess is None:
        return []
    per = [_read(authority.indexer, sess, project_id, p, q, terms) for p in authority.live_projections_for(sess, project_id)]
    return _merge(per, min(k, MAX_PASSAGES))


def search_as_agent(authority: Any, project_id: str, query: str, agent_id: str, *, k: int = MAX_PASSAGES) -> List[Passage]:
    """Passages from the live registrations the person authorized THIS agent to read, each read as the session that made it (see the module docstring).
    An agent no source was authorized for (the default) reads nothing, whatever it holds."""
    q = str(query or "")[:MAX_QUERY_CHARS]
    terms = query_terms(q)
    if not terms:
        return []
    per = [_read(authority.indexer, sess, project_id, proj, q, terms) for sess, proj in authority.agent_registrations(project_id, agent_id)]
    return _merge(per, min(k, MAX_PASSAGES))


@dataclass(frozen=True)
class Unit:
    """One paragraph or clause of a registered file, as the index holds it, with where it is (the passage's own provenance)."""
    source_id: str
    source_name: str
    path: str
    idx: int
    line_start: Optional[int]
    line_end: Optional[int]
    page: Optional[int]
    text: str

    @property
    def doc(self) -> str:
        return f"{self.source_id}\x00{self.path}"

    @property
    def locator(self) -> str:
        if self.page:
            return f"{self.path} p.{self.page}"
        if self.line_start:
            return f"{self.path}:{self.line_start}" if self.line_end in (None, self.line_start) else f"{self.path}:{self.line_start}-{self.line_end}"
        return self.path


@dataclass(frozen=True)
class Scan:
    units: Tuple[Unit, ...] = ()
    available: bool = True        # False: no registered source could be scanned (a store that keeps no units), so nothing is known about amendments
    complete: bool = True         # False: not every unit of every source was read (a cap, or a source that stopped being registered during the scan)
    revoked: bool = False         # a registration ended while the scan ran: what it had read of that source was discarded
    unread: int = 0               # documents that were meant to be read and were not


def scan_as_person(authority: Any, project_id: str) -> Scan:
    """Every unit of the CURRENT request's own registrations, read under the same lease and revocation checks as :func:`search_as_person` (``RagIndexer.scan_units``). No session, no sources, no scan."""
    sess = current_session.get()
    if sess is None:
        return Scan(available=False)
    scan = getattr(authority.indexer, "scan_units", None)
    if scan is None:
        return Scan(available=False)
    units: List[Unit] = []
    available, complete, revoked, unread = False, True, False, 0
    for proj in authority.live_projections_for(sess, project_id):
        try:
            with acting_as(sess):
                got = scan(project_id, proj["source_id"])
        except SourceRevoked:
            revoked, complete = True, False
            continue
        if got is None:
            complete = False
            continue
        available = True
        complete = complete and bool(got.get("complete", True))
        stats = proj.get("stats") if isinstance(proj.get("stats"), dict) else {}
        unread += int(got.get("unread", 0) or 0) + int(stats.get("not_read_documents", 0) or 0)
        sid, name = str(proj["source_id"]), str(proj.get("name", ""))
        units.extend(Unit(sid, name, str(u["path"]), int(u["idx"]), u.get("line_start"), u.get("line_end"), u.get("page"), str(u["text"])) for u in got["units"])
    return Scan(tuple(units), available, complete and not revoked, revoked, unread)


def has_sources(authority: Any, project_id: str) -> bool:
    sess = current_session.get()
    return sess is not None and bool(authority.live_projections_for(sess, project_id))
