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
from typing import Any, Dict, List, Optional

from agentic_os.desktop_sources import SourceRevoked, acting_as, current_session

from .fts_store import query_terms

MAX_PASSAGES = 4
MAX_QUERY_CHARS = 500
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


@dataclass(frozen=True)
class Passage:
    n: int
    source_id: str
    source_name: str
    locator: str
    text: str
    file_chunks: int = 0          # how many sections the whole file has (0 = unknown)
    # where the passage lies, for its contract facts (agentic_os/knowledge/facts.py); never shown (not in ``public``)
    registration_id: str = ""
    path: str = ""
    start: int = -1
    end: int = -1

    @property
    def file(self) -> str:
        """The file this passage is from: its locator without the line range or page."""
        return re.sub(r"(:\d+(-\d+)?| p\.\d+)$", "", self.locator or self.source_name)

    def public(self) -> Dict[str, Any]:
        d = {"n": self.n, "source": self.source_name, "source_id": self.source_id, "locator": self.locator, "passage": self.text}
        if self.file_chunks:
            d["file_sections"] = self.file_chunks
        return d


def _matches_enough(terms: List[str], text: str) -> bool:
    if not terms:
        return False
    have = {w.casefold() for w in _WORD.findall(text)}
    hit = sum(1 for t in terms if t.casefold() in have)
    return hit >= min(2, len(terms))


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
    facts_of = getattr(indexer, "facts_of", None)
    fi = facts_of(project_id, projection["source_id"]) if callable(facts_of) else None
    reg = str(getattr(fi, "registration_id", "") or "")
    for r in ev.refs:
        text = getattr(r, "passage", "") or getattr(r, "summary", "")
        if text and _matches_enough(terms, text):
            out.append({"source_id": projection["source_id"], "source": str(projection.get("name", "")), "locator": getattr(r, "locator", "") or "", "text": text,
                        "file_chunks": int(getattr(r, "file_chunks", 0) or 0), "registration_id": reg, "path": str(getattr(r, "doc_path", "") or ""),
                        "start": int(getattr(r, "char_start", -1)), "end": int(getattr(r, "char_end", -1))})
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
                    out.append(Passage(len(out) + 1, r["source_id"], r["source"], r["locator"], r["text"], r.get("file_chunks", 0),
                                       r.get("registration_id", ""), r.get("path", ""), r.get("start", -1), r.get("end", -1)))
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


def has_sources(authority: Any, project_id: str) -> bool:
    sess = current_session.get()
    return sess is not None and bool(authority.live_projections_for(sess, project_id))
