"""The identity graph: one persisted, tenant-scoped record of who is who across every system and channel.

What it keeps, per tenant: an entity (a person or an organisation) with the contact points it can be reached on
(``runtime_contracts.business.ContactPoint``: email, E.164 phone, channel handle), the ``(system, external_id)`` bindings
that say what each app calls it, and an append-only lineage of every merge, split and attachment. A contact point belongs to
at most one entity per tenant, so a lookup by point is exact.

Deciding what an observation means. Every observation (a lead, an inbound message, a CRM record) carries some points and
bindings. Points already known say which entity it is about; points not known yet are *new*:

* nothing known: a new entity.
* known points of one entity, nothing new: the same entity, seen again.
* known points of one entity and something new: the existing ``resolve_entity`` ladder
  (``agentic_os.integrations.business.entity_resolution``) scores the observation against that entity. Only a
  ``RESOLVED`` answer attaches the new points to it. ``PROBABLE`` (for instance an exact phone and nothing stronger) is
  **parked** for a person unless the caller opts in, and says so in the lineage.
* known points of two or more entities: the observation links entities. That is never decided here: it is **parked**
  with the ladder's verdict (``AMBIGUOUS`` when the two matches are comparably strong), and a person approves a merge,
  separates the two, or dismisses it. A pair a person has separated is remembered, so the same observation does not
  come back every time.

Nothing here merges two existing entities by itself. A merge is an act with an actor, recorded with the points and
bindings it moved, and ``unmerge`` and ``split`` undo it.

Erasure removes a subject's contact points, bindings, name, lineage detail and anything parked about them, with
``secure_delete`` on and the write-ahead log truncated, and leaves a tombstone row (an opaque id, a time and who asked) that
holds no personal data. :meth:`find_remnants` searches every table and the database files for given values, so the claim
can be checked rather than believed. It is file deletion, not a wipe of the medium: backups and file-system snapshots are
outside what a store can reach, and a suppression recorded in the consent store is deliberately kept (an opt-out must
survive the erasure of the person who made it).

Why a SQLite table behind a port and not the shared graph contracts (``runtime_contracts.graph``): see
``docs/integrations/CONTRACTS.md``. The store does not import the graph package, so it works whether or not it is installed.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from itertools import combinations, product
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple, Union, runtime_checkable

try:
    from runtime_contracts.business import ContactKind, ContactPoint, ContactPointError, IdentityRecord
    from runtime_contracts.business import ResolutionState as RecordState
except ImportError as exc:                                   # pragma: no cover - depends on the installed release
    raise ImportError("the identity graph needs a runtime-contracts release that includes runtime_contracts.business "
                      "(contact-point normalisation and IdentityRecord)") from exc

from ._sqlite import SqliteFile
from ..integrations.business.entity_resolution import (
    EntityMatch, EntityQuery, ResolutionState, Thresholds, resolve_entity)

IDENTITY_STORE_VERSION = "identity-graph/v1"

ACTIVE, MERGED, ERASED = "active", "merged", "erased"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entities(
  tenant TEXT NOT NULL, entity_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'person',
  status TEXT NOT NULL, merged_into TEXT, name TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'resolved', confidence TEXT NOT NULL DEFAULT '1',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY (tenant, entity_id));
CREATE TABLE IF NOT EXISTS points(
  tenant TEXT NOT NULL, key TEXT NOT NULL, entity_id TEXT NOT NULL, first_seen TEXT NOT NULL,
  PRIMARY KEY (tenant, key));
CREATE INDEX IF NOT EXISTS points_entity ON points(tenant, entity_id);
CREATE TABLE IF NOT EXISTS bindings(
  tenant TEXT NOT NULL, system TEXT NOT NULL, external_id TEXT NOT NULL, entity_id TEXT NOT NULL, first_seen TEXT NOT NULL,
  PRIMARY KEY (tenant, system, external_id));
CREATE INDEX IF NOT EXISTS bindings_entity ON bindings(tenant, entity_id);
-- lineage holds no personal data: operations, opaque ids, who, when. What moved is in lineage_detail, which erasure removes.
CREATE TABLE IF NOT EXISTS lineage(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, op TEXT NOT NULL, entity_id TEXT NOT NULL,
  related_id TEXT NOT NULL DEFAULT '', actor TEXT NOT NULL, at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS lineage_entity ON lineage(tenant, entity_id);
CREATE TRIGGER IF NOT EXISTS lineage_no_update BEFORE UPDATE ON lineage BEGIN SELECT RAISE(ABORT, 'lineage is append-only'); END;
CREATE TRIGGER IF NOT EXISTS lineage_no_delete BEFORE DELETE ON lineage BEGIN SELECT RAISE(ABORT, 'lineage is append-only'); END;
CREATE TABLE IF NOT EXISTS lineage_detail(
  seq INTEGER PRIMARY KEY, tenant TEXT NOT NULL, entity_id TEXT NOT NULL, related_id TEXT NOT NULL DEFAULT '', body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS parked(
  item_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, state TEXT NOT NULL, ladder TEXT NOT NULL, reason TEXT NOT NULL,
  entity_ids TEXT NOT NULL, observation TEXT NOT NULL, created_at TEXT NOT NULL,
  resolved_by TEXT NOT NULL DEFAULT '', resolved_at TEXT NOT NULL DEFAULT '', resolution TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS parked_tenant ON parked(tenant, state);
CREATE TABLE IF NOT EXISTS distinct_pairs(
  tenant TEXT NOT NULL, a TEXT NOT NULL, b TEXT NOT NULL, decided_by TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (tenant, a, b));
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
INSERT OR IGNORE INTO meta(k, v) VALUES ('version', 'identity-graph/v1');
"""


class IdentityError(RuntimeError):
    """A refused identity operation (unknown entity, an erased entity, a missing actor ...). Never raised for a
    value that is merely not found by ``find``/``get``, which answer ``None``."""


class BindingConflict(IdentityError):
    """A ``(system, external_id)`` pair is already bound to another entity in this tenant."""


# ── results ──────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Observation:
    """What an observation did. ``state``: ``created`` | ``matched`` | ``attached`` | ``parked`` | ``conflict`` | ``no_keys``."""
    state: str
    entity_id: Optional[str] = None
    attached: Tuple[str, ...] = ()              # contact-point keys and bindings added to the entity
    parked_item: Optional[str] = None
    ladder: Optional[str] = None                # the resolution ladder's verdict when it was consulted
    rejected: Tuple[str, ...] = ()              # raw values that did not normalise into a contact point


@dataclass(frozen=True)
class ParkedItem:
    item_id: str
    state: str                                   # open | approved | separated | dismissed
    ladder: str                                  # the ladder's verdict that parked it
    reason: str
    entity_ids: Tuple[str, ...]
    points: Tuple[str, ...]                      # the observation's contact-point keys
    bindings: Tuple[Tuple[str, str], ...]
    created_at: str
    resolved_by: str = ""


@dataclass(frozen=True)
class LineageEntry:
    seq: int
    op: str                                      # create | attach | merge | unmerge | split | confirm | bind | separate | erase
    entity_id: str
    related_id: str
    actor: str
    at: str
    detail: Optional[Dict[str, Any]]             # None once the subject was erased


@dataclass(frozen=True)
class ErasureReport:
    tenant: str
    entities: Tuple[str, ...]                    # every entity erased (the subject's merged family)
    points: int
    bindings: int
    parked: int
    lineage_details: int


@dataclass(frozen=True)
class Remnant:
    where: str                                   # "table.column" or "file:<name>"
    needle: str


# ── the port ─────────────────────────────────────────────────────────────────────────────────────────────────
@runtime_checkable
class IdentityGraphPort(Protocol):
    """What the rest of the system depends on. The SQLite store below implements it; another backend can too."""

    def observe(self, tenant: str, *, points: Sequence[Union[ContactPoint, str]] = (), bindings: Sequence[Tuple[str, str]] = (),
                name: str = "", kind: str = "person", actor: str = "system", evidence_ref: str = "",
                allow_probable: bool = False) -> Observation: ...
    def find(self, tenant: str, point: Union[ContactPoint, str]) -> Optional[str]: ...
    def get(self, tenant: str, entity_id: str) -> Optional[IdentityRecord]: ...
    def merge(self, tenant: str, keep: str, drop: str, *, actor: str, evidence_ref: str = "") -> str: ...
    def split(self, tenant: str, entity_id: str, *, points: Sequence[Union[ContactPoint, str]] = (),
              bindings: Sequence[Tuple[str, str]] = (), actor: str, reason: str = "") -> str: ...
    def unmerge(self, tenant: str, dropped_id: str, *, actor: str) -> str: ...
    def erase(self, tenant: str, subject: Union[ContactPoint, str], *, actor: str, reason: str = "") -> ErasureReport: ...


def _now(clock: Callable[[], float]) -> str:
    t = clock()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int((t % 1) * 1000):03d}Z"


def _point(p: Union[ContactPoint, str]) -> ContactPoint:
    return p if isinstance(p, ContactPoint) else ContactPoint.from_key(p)


def _pair(a: str, b: str) -> Tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def _new_id() -> str:
    return "ent_" + uuid.uuid4().hex[:16]


@dataclass(frozen=True)
class _Candidate:
    """An entity as the ladder sees it (``resolve_entity`` is duck-typed over name, email, phone, domain, external_ids)."""
    entity_id: str
    name: str
    email: str
    phone: str
    external_ids: Dict[str, str]
    domain: str = ""

    def digest(self) -> str:          # resolve_entity names a candidate by its digest when it has no provenance
        return self.entity_id


_RANK = {ResolutionState.AMBIGUOUS: 4, ResolutionState.RESOLVED: 3, ResolutionState.PROBABLE: 2, ResolutionState.UNRESOLVED: 1}


class SqliteIdentityStore:
    """The persisted identity graph. One SQLite file; every statement is bound to a tenant."""

    def __init__(self, path: str, *, clock: Callable[[], float] = time.time, thresholds: Optional[Thresholds] = None) -> None:
        self._db = SqliteFile(path, _SCHEMA, what="identity graph")
        self._clock = clock
        self._th = thresholds or Thresholds()

    @property
    def path(self) -> str:
        return self._db.path

    def close(self) -> None:
        self._db.close()

    # ── internals ───────────────────────────────────────────────────────────────────────────────────────────
    def _row_entity(self, c: sqlite3.Connection, tenant: str, entity_id: str) -> Optional[sqlite3.Row]:
        return c.execute("SELECT * FROM entities WHERE tenant=? AND entity_id=?", (tenant, entity_id)).fetchone()

    def _survivor(self, c: sqlite3.Connection, tenant: str, entity_id: str) -> Optional[sqlite3.Row]:
        seen = set()
        row = self._row_entity(c, tenant, entity_id)
        while row is not None and row["status"] == MERGED and row["entity_id"] not in seen:
            seen.add(row["entity_id"])
            row = self._row_entity(c, tenant, row["merged_into"])
        return row

    def _active(self, c: sqlite3.Connection, tenant: str, entity_id: str) -> sqlite3.Row:
        row = self._row_entity(c, tenant, entity_id)
        if row is None:
            raise IdentityError(f"no entity {entity_id!r} in this tenant")
        if row["status"] != ACTIVE:
            raise IdentityError(f"entity {entity_id!r} is {row['status']}, not active")
        return row

    def _log(self, c: sqlite3.Connection, tenant: str, op: str, entity_id: str, actor: str, *, related: str = "",
             detail: Optional[dict] = None) -> int:
        cur = c.execute("INSERT INTO lineage(tenant, op, entity_id, related_id, actor, at) VALUES (?,?,?,?,?,?)",
                        (tenant, op, entity_id, related, actor, _now(self._clock)))
        seq = cur.lastrowid
        if detail:
            c.execute("INSERT INTO lineage_detail(seq, tenant, entity_id, related_id, body) VALUES (?,?,?,?,?)",
                      (seq, tenant, entity_id, related, json.dumps(detail, sort_keys=True)))
        return seq

    def _add_keys(self, c: sqlite3.Connection, tenant: str, entity_id: str, keys: Iterable[str],
                  bindings: Iterable[Tuple[str, str]]) -> None:
        now = _now(self._clock)
        for k in keys:
            c.execute("INSERT INTO points(tenant, key, entity_id, first_seen) VALUES (?,?,?,?)", (tenant, k, entity_id, now))
        for s, e in bindings:
            c.execute("INSERT INTO bindings(tenant, system, external_id, entity_id, first_seen) VALUES (?,?,?,?,?)",
                      (tenant, s, e, entity_id, now))
        c.execute("UPDATE entities SET updated_at=? WHERE tenant=? AND entity_id=?", (now, tenant, entity_id))

    def _create(self, c: sqlite3.Connection, tenant: str, *, entity_id: str = "", kind: str = "person", name: str = "",
                state: str = "resolved", confidence: str = "1") -> str:
        eid = entity_id or _new_id()
        now = _now(self._clock)
        c.execute("INSERT INTO entities(tenant, entity_id, kind, status, name, state, confidence, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", (tenant, eid, kind, ACTIVE, name, state, confidence, now, now))
        return eid

    def _distinct(self, c: sqlite3.Connection, tenant: str, a: str, b: str) -> bool:
        x, y = _pair(a, b)
        return c.execute("SELECT 1 FROM distinct_pairs WHERE tenant=? AND a=? AND b=?", (tenant, x, y)).fetchone() is not None

    def _mark_distinct(self, c: sqlite3.Connection, tenant: str, a: str, b: str, by: str) -> None:
        x, y = _pair(a, b)
        c.execute("INSERT OR IGNORE INTO distinct_pairs(tenant, a, b, decided_by, at) VALUES (?,?,?,?,?)",
                  (tenant, x, y, by, _now(self._clock)))

    def _points_of(self, c: sqlite3.Connection, tenant: str, entity_id: str) -> List[str]:
        return [r["key"] for r in c.execute("SELECT key FROM points WHERE tenant=? AND entity_id=? ORDER BY key", (tenant, entity_id))]

    def _bindings_of(self, c: sqlite3.Connection, tenant: str, entity_id: str) -> List[Tuple[str, str]]:
        return [(r["system"], r["external_id"]) for r in c.execute(
            "SELECT system, external_id FROM bindings WHERE tenant=? AND entity_id=? ORDER BY system, external_id", (tenant, entity_id))]

    # ── the ladder, fed with the candidates an observation shares a key with ────────────────────────────────
    def _candidate(self, c: sqlite3.Connection, tenant: str, row: sqlite3.Row, q: EntityQuery) -> "_Candidate":
        pts = [ContactPoint.from_key(k) for k in self._points_of(c, tenant, row["entity_id"])]
        emails = [p.value for p in pts if p.kind is ContactKind.EMAIL]
        phones = [p.value for p in pts if p.kind is ContactKind.PHONE]
        ext: Dict[str, List[str]] = {}
        for p in pts:
            if p.kind is ContactKind.HANDLE:
                ext.setdefault(f"handle.{p.channel}", []).append(p.value)
        for s, e in self._bindings_of(c, tenant, row["entity_id"]):
            ext.setdefault(f"binding.{s}", []).append(e)

        def pick(values: List[str], want: str) -> str:
            return want if want in values else (values[0] if values else "")

        return _Candidate(row["entity_id"], row["name"], pick(emails, q.email), pick(phones, q.phone),
                          {k: pick(v, q.external_ids.get(k, "")) for k, v in ext.items()})

    def _ladder(self, c: sqlite3.Connection, tenant: str, rows: List[sqlite3.Row], points: List[ContactPoint],
                bindings: List[Tuple[str, str]], name: str) -> EntityMatch:
        ext: Dict[str, str] = {}
        for p in points:
            if p.kind is ContactKind.HANDLE:
                ext[f"handle.{p.channel}"] = p.value
        for s, e in bindings:
            ext[f"binding.{s}"] = e
        emails = [p.value for p in points if p.kind is ContactKind.EMAIL] or [""]
        phones = [p.value for p in points if p.kind is ContactKind.PHONE] or [""]
        best: Optional[EntityMatch] = None
        for em, ph in list(product(emails, phones))[:16]:
            q = EntityQuery(name=name, email=em, phone=ph, external_ids=ext)
            m = resolve_entity(q, [self._candidate(c, tenant, r, q) for r in rows], thresholds=self._th)
            if best is None or _RANK[m.state] > _RANK[best.state] or (
                    m.state is best.state and m.confidence > best.confidence):
                best = m
        assert best is not None
        return best

    # ── observe ─────────────────────────────────────────────────────────────────────────────────────────────
    def observe(self, tenant: str, *, points: Sequence[Union[ContactPoint, str]] = (), bindings: Sequence[Tuple[str, str]] = (),
                name: str = "", kind: str = "person", actor: str = "system", evidence_ref: str = "",
                allow_probable: bool = False, rejected: Sequence[str] = ()) -> Observation:
        """Apply one observation (see the module docstring). ``rejected`` carries raw values the caller could not normalise,
        so the result can report them."""
        pts = list(dict.fromkeys(_point(p) for p in points))
        keys = [p.key for p in pts]
        binds = list(dict.fromkeys((str(s), str(e)) for s, e in bindings if s and e))
        rej = tuple(rejected)
        if kind not in ("person", "organization"):
            raise IdentityError("kind is 'person' or 'organization'")
        if not keys and not binds:
            return Observation("no_keys", rejected=rej)
        with self._db.tx() as c:
            known: Dict[str, str] = {}
            for k in keys:
                r = c.execute("SELECT entity_id FROM points WHERE tenant=? AND key=?", (tenant, k)).fetchone()
                if r:
                    known[k] = r["entity_id"]
            known_b: Dict[Tuple[str, str], str] = {}
            for s, e in binds:
                r = c.execute("SELECT entity_id FROM bindings WHERE tenant=? AND system=? AND external_id=?", (tenant, s, e)).fetchone()
                if r:
                    known_b[(s, e)] = r["entity_id"]
            involved = sorted(set(known.values()) | set(known_b.values()))
            new_keys = [k for k in keys if k not in known]
            new_binds = [b for b in binds if b not in known_b]

            if not involved:
                eid = self._create(c, tenant, kind=kind, name=name)
                self._add_keys(c, tenant, eid, new_keys, new_binds)
                self._log(c, tenant, "create", eid, actor, detail={"points": new_keys, "bindings": [list(b) for b in new_binds],
                                                                    "evidence_ref": evidence_ref})
                return Observation("created", eid, tuple(new_keys) + tuple(f"{s}:{e}" for s, e in new_binds), rejected=rej)

            rows = [self._active(c, tenant, e) for e in involved]
            if len(involved) == 1:
                row = rows[0]
                if not new_keys and not new_binds:
                    if name and not row["name"]:
                        c.execute("UPDATE entities SET name=?, updated_at=? WHERE tenant=? AND entity_id=?",
                                  (name, _now(self._clock), tenant, row["entity_id"]))
                    return Observation("matched", row["entity_id"], rejected=rej)
                m = self._ladder(c, tenant, rows, pts, binds, name)
                if m.state is ResolutionState.RESOLVED or (m.state is ResolutionState.PROBABLE and allow_probable):
                    self._add_keys(c, tenant, row["entity_id"], new_keys, new_binds)
                    if m.state is ResolutionState.PROBABLE:
                        c.execute("UPDATE entities SET state='probable', confidence=? WHERE tenant=? AND entity_id=?",
                                  (f"{m.confidence:g}", tenant, row["entity_id"]))
                    if name and not row["name"]:
                        c.execute("UPDATE entities SET name=? WHERE tenant=? AND entity_id=?", (name, tenant, row["entity_id"]))
                    self._log(c, tenant, "attach", row["entity_id"], actor, detail={
                        "points": new_keys, "bindings": [list(b) for b in new_binds], "ladder": m.state.value,
                        "matched_on": m.matched_on, "confidence": m.confidence, "evidence_ref": evidence_ref})
                    return Observation("attached", row["entity_id"], tuple(new_keys) + tuple(f"{s}:{e}" for s, e in new_binds),
                                       ladder=m.state.value, rejected=rej)
                reason = (f"matched on {m.matched_on} at {m.confidence:g}: below the confidence that may act alone"
                          if m.state is ResolutionState.PROBABLE else f"the ladder answered {m.state.value}")
                item = self._park(c, tenant, m.state.value, reason, involved, keys, binds, name, kind, evidence_ref)
                return Observation("parked", row["entity_id"], parked_item=item, ladder=m.state.value, rejected=rej)

            # the observation links several entities: never decided here
            if all(self._distinct(c, tenant, a, b) for a, b in combinations(involved, 2)):
                return Observation("conflict", None, ladder="separated", rejected=rej)
            m = self._ladder(c, tenant, rows, pts, binds, name)
            ladder = m.state.value if m.state is not ResolutionState.RESOLVED else "resolved"
            reason = (f"the observation links {len(involved)} entities; the ladder answered {ladder} "
                      f"(best confidence {m.confidence:g}); only a person merges entities")
            item = self._park(c, tenant, ladder, reason, involved, keys, binds, name, kind, evidence_ref)
            return Observation("parked", None, parked_item=item, ladder=ladder, rejected=rej)

    def observe_object(self, tenant: str, obj: Any, *, actor: str = "system", allow_probable: bool = False) -> Observation:
        """Observe a promoted ``runtime_contracts.business.BusinessObject``: its normalised contact points, its provider
        binding (``provenance.provider`` and ``provider_ref``) and its name."""
        pts = obj.contact_points()
        prov = obj.provenance
        binds = [(prov.provider, prov.provider_ref)] if prov.provider_ref else []
        name = getattr(obj, "name", "") or " ".join(p for p in (getattr(obj, "first_name", ""), getattr(obj, "last_name", "")) if p)
        kind = "organization" if obj.entity_kind.value in ("organization", "account") else "person"
        return self.observe(tenant, points=pts, bindings=binds, name=name, kind=kind, actor=actor,
                            evidence_ref=(prov.evidence_refs[0] if prov.evidence_refs else ""), allow_probable=allow_probable,
                            rejected=obj.rejected_contact_values())

    def _park(self, c, tenant, ladder, reason, involved, keys, binds, name, kind, evidence_ref) -> str:
        body = {"points": sorted(keys), "bindings": sorted([list(b) for b in binds]), "name": name, "kind": kind,
                "evidence_ref": evidence_ref}
        obs = json.dumps(body, sort_keys=True)
        ents = json.dumps(sorted(involved))
        dup = c.execute("SELECT item_id FROM parked WHERE tenant=? AND state='open' AND entity_ids=? AND observation=?",
                        (tenant, ents, obs)).fetchone()
        if dup:
            return dup["item_id"]
        item = "park_" + uuid.uuid4().hex[:16]
        c.execute("INSERT INTO parked(item_id, tenant, state, ladder, reason, entity_ids, observation, created_at) VALUES (?,?,?,?,?,?,?,?)",
                  (item, tenant, "open", ladder, reason, ents, obs, _now(self._clock)))
        return item

    # ── reading ─────────────────────────────────────────────────────────────────────────────────────────────
    def find(self, tenant: str, point: Union[ContactPoint, str]) -> Optional[str]:
        k = _point(point).key
        with self._db.tx() as c:
            r = c.execute("SELECT entity_id FROM points WHERE tenant=? AND key=?", (tenant, k)).fetchone()
            return r["entity_id"] if r else None

    def find_binding(self, tenant: str, system: str, external_id: str) -> Optional[str]:
        with self._db.tx() as c:
            r = c.execute("SELECT entity_id FROM bindings WHERE tenant=? AND system=? AND external_id=?",
                          (tenant, system, external_id)).fetchone()
            return r["entity_id"] if r else None

    def get(self, tenant: str, entity_id: str) -> Optional[IdentityRecord]:
        """The surviving entity ``entity_id`` stands for (a merged entity answers as the one it was merged into), or
        ``None`` when it does not exist in this tenant or has been erased."""
        with self._db.tx() as c:
            row = self._survivor(c, tenant, entity_id)
            if row is None or row["status"] != ACTIVE:
                return None
            eid = row["entity_id"]
            return IdentityRecord(
                tenant=tenant, entity_id=eid, kind=row["kind"],
                contact_points=tuple(ContactPoint.from_key(k) for k in self._points_of(c, tenant, eid)),
                aliases=(row["name"],) if row["name"] else (), bindings=tuple(self._bindings_of(c, tenant, eid)),
                state=RecordState(row["state"]), confidence=row["confidence"])

    def entities(self, tenant: str) -> List[str]:
        with self._db.tx() as c:
            return [r["entity_id"] for r in c.execute(
                "SELECT entity_id FROM entities WHERE tenant=? AND status='active' ORDER BY entity_id", (tenant,))]

    def lineage(self, tenant: str, entity_id: str = "") -> List[LineageEntry]:
        with self._db.tx() as c:
            if entity_id:
                rows = c.execute("SELECT * FROM lineage WHERE tenant=? AND (entity_id=? OR related_id=?) ORDER BY seq",
                                 (tenant, entity_id, entity_id)).fetchall()
            else:
                rows = c.execute("SELECT * FROM lineage WHERE tenant=? ORDER BY seq", (tenant,)).fetchall()
            out = []
            for r in rows:
                d = c.execute("SELECT body FROM lineage_detail WHERE seq=?", (r["seq"],)).fetchone()
                out.append(LineageEntry(r["seq"], r["op"], r["entity_id"], r["related_id"], r["actor"], r["at"],
                                        json.loads(d["body"]) if d else None))
            return out

    def parked(self, tenant: str, state: str = "open") -> List[ParkedItem]:
        with self._db.tx() as c:
            rows = c.execute("SELECT * FROM parked WHERE tenant=? AND state=? ORDER BY created_at, item_id", (tenant, state)).fetchall()
            return [self._item(r) for r in rows]

    @staticmethod
    def _item(r: sqlite3.Row) -> ParkedItem:
        o = json.loads(r["observation"])
        return ParkedItem(r["item_id"], r["state"], r["ladder"], r["reason"], tuple(json.loads(r["entity_ids"])), tuple(o["points"]),
                          tuple((s, e) for s, e in o["bindings"]), r["created_at"], r["resolved_by"])

    # ── acts by a person ────────────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _need_actor(actor: str) -> None:
        if not actor or not actor.strip() or actor == "system":
            raise IdentityError("merging, splitting and resolving a parked item are acts by a named person, not by 'system'")

    def _do_merge(self, c: sqlite3.Connection, tenant: str, keep: str, drop: str, actor: str, evidence_ref: str,
                  override_distinct: bool = False) -> None:
        if keep == drop:
            raise IdentityError("cannot merge an entity into itself")
        k, d = self._active(c, tenant, keep), self._active(c, tenant, drop)
        if self._distinct(c, tenant, keep, drop) and not override_distinct:
            raise IdentityError("a person decided these two are different people; pass override_distinct to merge them anyway")
        pts, binds = self._points_of(c, tenant, drop), self._bindings_of(c, tenant, drop)
        c.execute("UPDATE points SET entity_id=? WHERE tenant=? AND entity_id=?", (keep, tenant, drop))
        c.execute("UPDATE bindings SET entity_id=? WHERE tenant=? AND entity_id=?", (keep, tenant, drop))
        now = _now(self._clock)
        c.execute("UPDATE entities SET status='merged', merged_into=?, updated_at=? WHERE tenant=? AND entity_id=?", (keep, now, tenant, drop))
        c.execute("UPDATE entities SET name=CASE WHEN name='' THEN ? ELSE name END, state='resolved', confidence='1', updated_at=? "
                  "WHERE tenant=? AND entity_id=?", (d["name"], now, tenant, keep))
        self._log(c, tenant, "merge", keep, actor, related=drop, detail={
            "points": pts, "bindings": [list(b) for b in binds], "dropped_name": d["name"], "evidence_ref": evidence_ref})

    def merge(self, tenant: str, keep: str, drop: str, *, actor: str, evidence_ref: str = "", override_distinct: bool = False) -> str:
        """Merge ``drop`` into ``keep``. A named person's act; recorded with what moved, so it can be undone."""
        self._need_actor(actor)
        with self._db.tx() as c:
            self._do_merge(c, tenant, keep, drop, actor, evidence_ref, override_distinct)
        return keep

    def split(self, tenant: str, entity_id: str, *, points: Sequence[Union[ContactPoint, str]] = (),
              bindings: Sequence[Tuple[str, str]] = (), actor: str, reason: str = "") -> str:
        """Carve the given points and bindings out of ``entity_id`` into a new entity; the two are then recorded as
        different people, so an observation linking them parks as a conflict instead of asking again."""
        self._need_actor(actor)
        keys = [_point(p).key for p in points]
        binds = [(str(s), str(e)) for s, e in bindings]
        if not keys and not binds:
            raise IdentityError("nothing to split out")
        with self._db.tx() as c:
            src = self._active(c, tenant, entity_id)
            have_p, have_b = set(self._points_of(c, tenant, entity_id)), set(self._bindings_of(c, tenant, entity_id))
            if not set(keys) <= have_p or not set(binds) <= have_b:
                raise IdentityError("only points and bindings that belong to the entity can be split out of it")
            new = self._create(c, tenant, kind=src["kind"])
            for k in keys:
                c.execute("UPDATE points SET entity_id=? WHERE tenant=? AND key=?", (new, tenant, k))
            for s, e in binds:
                c.execute("UPDATE bindings SET entity_id=? WHERE tenant=? AND system=? AND external_id=?", (new, tenant, s, e))
            self._mark_distinct(c, tenant, entity_id, new, actor)
            self._log(c, tenant, "split", entity_id, actor, related=new, detail={
                "points": keys, "bindings": [list(b) for b in binds], "reason": reason})
            return new

    def unmerge(self, tenant: str, dropped_id: str, *, actor: str) -> str:
        """Undo the merge that absorbed ``dropped_id``: it becomes active again with the points and bindings it brought,
        as far as they are still on the entity it was merged into. The two are then recorded as different people."""
        self._need_actor(actor)
        with self._db.tx() as c:
            row = self._row_entity(c, tenant, dropped_id)
            if row is None or row["status"] != MERGED:
                raise IdentityError(f"{dropped_id!r} is not a merged entity")
            keep = row["merged_into"]
            m = c.execute("SELECT l.seq, d.body FROM lineage l LEFT JOIN lineage_detail d ON d.seq=l.seq "
                          "WHERE l.tenant=? AND l.op='merge' AND l.related_id=? AND l.entity_id=? ORDER BY l.seq DESC LIMIT 1",
                          (tenant, dropped_id, keep)).fetchone()
            if m is None or m["body"] is None:
                raise IdentityError("the merge detail is gone (the subject was erased), so it cannot be undone")
            body = json.loads(m["body"])
            now = _now(self._clock)
            c.execute("UPDATE entities SET status='active', merged_into=NULL, name=?, updated_at=? WHERE tenant=? AND entity_id=?",
                      (body.get("dropped_name", ""), now, tenant, dropped_id))
            for k in body["points"]:
                c.execute("UPDATE points SET entity_id=? WHERE tenant=? AND key=? AND entity_id=?", (dropped_id, tenant, k, keep))
            for s, e in body["bindings"]:
                c.execute("UPDATE bindings SET entity_id=? WHERE tenant=? AND system=? AND external_id=? AND entity_id=?",
                          (dropped_id, tenant, s, e, keep))
            self._mark_distinct(c, tenant, keep, dropped_id, actor)
            self._log(c, tenant, "unmerge", keep, actor, related=dropped_id, detail={"points": body["points"], "bindings": body["bindings"]})
            return dropped_id

    def confirm(self, tenant: str, entity_id: str, *, actor: str) -> None:
        """A person confirms an entity that was attached on a probable match: probable becomes resolved."""
        self._need_actor(actor)
        with self._db.tx() as c:
            self._active(c, tenant, entity_id)
            c.execute("UPDATE entities SET state='resolved', confidence='1', updated_at=? WHERE tenant=? AND entity_id=?",
                      (_now(self._clock), tenant, entity_id))
            self._log(c, tenant, "confirm", entity_id, actor)

    def bind(self, tenant: str, entity_id: str, system: str, external_id: str, *, actor: str = "system") -> None:
        with self._db.tx() as c:
            self._active(c, tenant, entity_id)
            owner = c.execute("SELECT entity_id FROM bindings WHERE tenant=? AND system=? AND external_id=?",
                              (tenant, system, external_id)).fetchone()
            if owner and owner["entity_id"] != entity_id:
                raise BindingConflict(f"{system}:{external_id} is bound to another entity in this tenant")
            if not owner:
                self._add_keys(c, tenant, entity_id, [], [(system, external_id)])
                self._log(c, tenant, "bind", entity_id, actor, detail={"bindings": [[system, external_id]]})

    # ── parked items ────────────────────────────────────────────────────────────────────────────────────────
    def _open_item(self, c: sqlite3.Connection, tenant: str, item_id: str) -> Tuple[sqlite3.Row, dict, List[str]]:
        r = c.execute("SELECT * FROM parked WHERE tenant=? AND item_id=?", (tenant, item_id)).fetchone()
        if r is None:
            raise IdentityError(f"no parked item {item_id!r} in this tenant")
        if r["state"] != "open":
            raise IdentityError(f"parked item {item_id!r} is already {r['state']}")
        obs = json.loads(r["observation"])
        ents = []
        for e in json.loads(r["entity_ids"]):
            s = self._survivor(c, tenant, e)
            if s is None or s["status"] != ACTIVE:
                raise IdentityError("an entity this item is about no longer exists (erased); dismiss it")
            if s["entity_id"] not in ents:
                ents.append(s["entity_id"])
        return r, obs, ents

    def _close_item(self, c: sqlite3.Connection, tenant: str, item_id: str, state: str, actor: str, resolution: str) -> None:
        c.execute("UPDATE parked SET state=?, resolved_by=?, resolved_at=?, resolution=? WHERE tenant=? AND item_id=?",
                  (state, actor, _now(self._clock), resolution, tenant, item_id))

    def approve(self, tenant: str, item_id: str, *, actor: str, keep: Optional[str] = None) -> str:
        """A person says these are one: merge the entities the item is about into ``keep`` (default: the oldest) and
        attach what the observation brought."""
        self._need_actor(actor)
        with self._db.tx() as c:
            r, obs, ents = self._open_item(c, tenant, item_id)
            keep = keep or min(ents, key=lambda e: self._row_entity(c, tenant, e)["created_at"])
            if keep not in ents:
                raise IdentityError("keep must be one of the entities the item is about")
            for e in ents:
                if e != keep:
                    self._do_merge(c, tenant, keep, e, actor, obs.get("evidence_ref", ""))
            self._attach_new(c, tenant, keep, obs, actor)
            self._close_item(c, tenant, item_id, "approved", actor, keep)
            return keep

    def separate(self, tenant: str, item_id: str, *, actor: str) -> Optional[str]:
        """A person says these are different: the entities are recorded as distinct and what the observation brought
        that is not yet known becomes a new entity (returned; ``None`` when it brought nothing new)."""
        self._need_actor(actor)
        with self._db.tx() as c:
            r, obs, ents = self._open_item(c, tenant, item_id)
            for a, b in combinations(ents, 2):
                self._mark_distinct(c, tenant, a, b, actor)
            new = None
            fresh_p = [k for k in obs["points"] if not c.execute("SELECT 1 FROM points WHERE tenant=? AND key=?", (tenant, k)).fetchone()]
            fresh_b = [(s, e) for s, e in obs["bindings"] if not c.execute(
                "SELECT 1 FROM bindings WHERE tenant=? AND system=? AND external_id=?", (tenant, s, e)).fetchone()]
            if fresh_p or fresh_b:
                new = self._create(c, tenant, kind=obs.get("kind", "person"), name=obs.get("name", ""))
                self._add_keys(c, tenant, new, fresh_p, fresh_b)
                for e in ents:
                    self._mark_distinct(c, tenant, e, new, actor)
                self._log(c, tenant, "separate", new, actor, detail={"points": fresh_p, "bindings": [list(b) for b in fresh_b],
                                                                      "from": ents})
            self._close_item(c, tenant, item_id, "separated", actor, new or "")
            return new

    def dismiss(self, tenant: str, item_id: str, *, actor: str) -> None:
        self._need_actor(actor)
        with self._db.tx() as c:
            self._open_item_row(c, tenant, item_id)
            self._close_item(c, tenant, item_id, "dismissed", actor, "")

    def _open_item_row(self, c: sqlite3.Connection, tenant: str, item_id: str) -> None:
        r = c.execute("SELECT state FROM parked WHERE tenant=? AND item_id=?", (tenant, item_id)).fetchone()
        if r is None:
            raise IdentityError(f"no parked item {item_id!r} in this tenant")
        if r["state"] != "open":
            raise IdentityError(f"parked item {item_id!r} is already {r['state']}")

    def _attach_new(self, c: sqlite3.Connection, tenant: str, entity_id: str, obs: dict, actor: str) -> None:
        pts = [k for k in obs["points"] if not c.execute("SELECT 1 FROM points WHERE tenant=? AND key=?", (tenant, k)).fetchone()]
        binds = [(s, e) for s, e in obs["bindings"] if not c.execute(
            "SELECT 1 FROM bindings WHERE tenant=? AND system=? AND external_id=?", (tenant, s, e)).fetchone()]
        if pts or binds:
            self._add_keys(c, tenant, entity_id, pts, binds)
            self._log(c, tenant, "attach", entity_id, actor, detail={"points": pts, "bindings": [list(b) for b in binds],
                                                                      "ladder": "confirmed by a person"})
        row = self._row_entity(c, tenant, entity_id)
        if obs.get("name") and not row["name"]:
            c.execute("UPDATE entities SET name=? WHERE tenant=? AND entity_id=?", (obs["name"], tenant, entity_id))

    # ── erasure ─────────────────────────────────────────────────────────────────────────────────────────────
    def erase(self, tenant: str, subject: Union[ContactPoint, str], *, actor: str, reason: str = "") -> ErasureReport:
        """Erase the person ``subject`` names: a contact point (or its key), or an entity id. Everything merged into that
        entity goes with it, because a merge said they were one person (split first if that was wrong)."""
        self._need_actor(actor)
        self._db.conn().execute("PRAGMA secure_delete=ON")        # per connection: freed pages are overwritten with zeros
        with self._db.tx() as c:
            eid = self._resolve_subject(c, tenant, subject)
            family = self._family(c, tenant, eid)
            marks = ",".join("?" * len(family))
            fam = tuple(family)
            all_keys = [r["key"] for r in c.execute(f"SELECT key FROM points WHERE tenant=? AND entity_id IN ({marks})", (tenant, *fam))]
            n_p = c.execute(f"DELETE FROM points WHERE tenant=? AND entity_id IN ({marks})", (tenant, *fam)).rowcount
            n_b = c.execute(f"DELETE FROM bindings WHERE tenant=? AND entity_id IN ({marks})", (tenant, *fam)).rowcount
            n_d = c.execute(f"DELETE FROM lineage_detail WHERE tenant=? AND (entity_id IN ({marks}) OR related_id IN ({marks}))",
                            (tenant, *fam, *fam)).rowcount
            c.execute(f"DELETE FROM distinct_pairs WHERE tenant=? AND (a IN ({marks}) OR b IN ({marks}))", (tenant, *fam, *fam))
            n_k = 0
            keyset = set(all_keys)
            for r in c.execute("SELECT item_id, entity_ids, observation FROM parked WHERE tenant=?", (tenant,)).fetchall():
                o = json.loads(r["observation"])
                about = set(json.loads(r["entity_ids"]))
                if about & set(fam) or keyset & set(o["points"]):
                    c.execute("DELETE FROM parked WHERE tenant=? AND item_id=?", (tenant, r["item_id"]))
                    n_k += 1
            now = _now(self._clock)
            c.execute(f"UPDATE entities SET status='erased', name='', merged_into=NULL, state='unresolved', confidence='0', updated_at=? "
                      f"WHERE tenant=? AND entity_id IN ({marks})", (now, tenant, *fam))
            for e in fam:
                self._log(c, tenant, "erase", e, actor)
        # a checkpoint cannot run inside the transaction; it empties the log, whose frames still hold the old pages
        self._db.conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return ErasureReport(tenant, tuple(sorted(family)), n_p, n_b, n_k, n_d)

    def _resolve_subject(self, c: sqlite3.Connection, tenant: str, subject: Union[ContactPoint, str]) -> str:
        if isinstance(subject, ContactPoint):
            r = c.execute("SELECT entity_id FROM points WHERE tenant=? AND key=?", (tenant, subject.key)).fetchone()
        else:
            try:
                key = ContactPoint.from_key(subject).key
                r = c.execute("SELECT entity_id FROM points WHERE tenant=? AND key=?", (tenant, key)).fetchone()
            except ContactPointError:
                row = self._survivor(c, tenant, subject)
                r = {"entity_id": row["entity_id"]} if row is not None and row["status"] == ACTIVE else None
        if r is None:
            raise IdentityError("no such subject in this tenant")
        return r["entity_id"]

    def _family(self, c: sqlite3.Connection, tenant: str, root: str) -> List[str]:
        out, todo = [root], [root]
        while todo:
            cur = todo.pop()
            for r in c.execute("SELECT entity_id FROM entities WHERE tenant=? AND merged_into=?", (tenant, cur)):
                if r["entity_id"] not in out:
                    out.append(r["entity_id"])
                    todo.append(r["entity_id"])
        return out

    def find_remnants(self, needles: Iterable[str], *, include_files: bool = True) -> List[Remnant]:
        """Where do these values still appear? Searches every text column of every table (case-insensitively) and the
        raw bytes of the database, its write-ahead log and its shared-memory file. An empty list means nothing was found."""
        wanted = [n for n in dict.fromkeys(needles) if n]
        found: List[Remnant] = []
        with self._db.tx() as c:
            for t in [r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]:
                cols = [r["name"] for r in c.execute(f"PRAGMA table_info({t})")]
                for col in cols:
                    for n in wanted:
                        hit = c.execute(f'SELECT 1 FROM "{t}" WHERE instr(lower(CAST("{col}" AS TEXT)), lower(?)) > 0 LIMIT 1', (n,)).fetchone()
                        if hit:
                            found.append(Remnant(f"{t}.{col}", n))
        if include_files:
            for suffix in ("", "-wal", "-shm"):
                p = self._db.path + suffix
                try:
                    data = open(p, "rb").read().lower()
                except OSError:
                    continue
                for n in wanted:
                    if n.lower().encode() in data:
                        found.append(Remnant(f"file:{os.path.basename(p)}", n))
        return found

    # ── the world IdentityGraph surface, per tenant ─────────────────────────────────────────────────────────
    def graph(self, tenant: str) -> "TenantIdentityGraph":
        return TenantIdentityGraph(self, tenant)


class TenantIdentityGraph:
    """The ``runtime_contracts.world.IdentityGraph`` surface (register / derive / resolve / reverse / projections) over the
    persisted store, bound to one tenant. Where the in-memory graph silently overwrote, this one refuses a native id that
    already belongs to another entity (``BindingConflict``)."""

    def __init__(self, store: SqliteIdentityStore, tenant: str) -> None:
        self._s, self._t = store, tenant

    def register(self, entity_id: str, app: str, native_id: str) -> None:
        s = self._s
        with s._db.tx() as c:
            row = s._row_entity(c, self._t, entity_id)
            if row is None:
                s._create(c, self._t, entity_id=entity_id)
            elif row["status"] != ACTIVE:
                raise IdentityError(f"entity {entity_id!r} is {row['status']}")
            owner = c.execute("SELECT entity_id FROM bindings WHERE tenant=? AND system=? AND external_id=?",
                              (self._t, app, native_id)).fetchone()
            if owner and owner["entity_id"] != entity_id:
                raise BindingConflict(f"{app}:{native_id} is bound to another entity in this tenant")
            c.execute("DELETE FROM bindings WHERE tenant=? AND entity_id=? AND system=? AND external_id<>?",
                      (self._t, entity_id, app, native_id))
            if not owner:
                s._add_keys(c, self._t, entity_id, [], [(app, native_id)])

    def derive(self, entity_id: str, app: str) -> str:
        from runtime_contracts.world import IdentityGraph
        return IdentityGraph().derive(entity_id, app)

    def resolve(self, entity_id: str, app: str) -> str:
        got = self.projections(entity_id).get(app)
        return got if got is not None else self.derive(entity_id, app)

    def reverse(self, app: str, native_id: str) -> Optional[str]:
        return self._s.find_binding(self._t, app, native_id)

    def projections(self, entity_id: str) -> Dict[str, str]:
        with self._s._db.tx() as c:
            row = self._s._survivor(c, self._t, entity_id)
            if row is None or row["status"] != ACTIVE:
                return {}
            out: Dict[str, str] = {}
            for sysname, ext in self._s._bindings_of(c, self._t, row["entity_id"]):
                out.setdefault(sysname, ext)
            return out


def open_identity_store(path: str, **kw: Any) -> SqliteIdentityStore:
    """The one way callers open the store. A backend over the shared graph contracts could be returned here later; every
    caller depends only on :class:`IdentityGraphPort`."""
    return SqliteIdentityStore(path, **kw)
