"""Resolve a person's context for ONE workflow run, deterministically, with the reason for every decision.

``resolve(support, entries, app_id=, workflow_id=, facts=)`` returns what applies and why:

1. Only ENABLED entries, in scope (global; this application; this workflow), whose KEY the capability declared, whose kind matches the key's role, whose
   value has the declared type, and whose scope level the key allows.
2. Evidence first. A key declared as a ``fact`` is never set from an entry; an entry that names one and disagrees with the live value loses and is
   reported in ``discrepancies``. Facts are passed in by the caller from the application's own records.
3. Per key, the most specific scope wins (workflow, then application, then global); among equals a constraint's stricter value wins, then the newer entry.
   Conventions are a set: every applicable entry applies, most specific first.
4. Nothing here decides an approval, a grant, a policy or an egress question; no entry can reach them (``model.RESERVED_ROOTS``), and a key that is not
   declared has no effect. Context changes what is PROPOSED, never what is ALLOWED.

Every entry that was considered appears in ``applied`` or ``skipped`` with a reason, so the person can see, and edit, what shaped a proposal.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping

from .declaration import ContextKey, ContextSupport
from .model import KIND_ROLE, SPECIFICITY, Entry

_NS_SEP = "."


@dataclass
class Resolution:
    capability_id: str = ""
    values: Dict[str, Any] = field(default_factory=dict)             # key -> the value in force (a default when no entry applies)
    sources: Dict[str, str] = field(default_factory=dict)            # key -> entry id, or "default"
    conventions: List[Dict[str, Any]] = field(default_factory=list)  # [{entry_id, value, level, ref}], most specific first
    applied: List[Dict[str, Any]] = field(default_factory=list)
    skipped: List[Dict[str, Any]] = field(default_factory=list)
    conflicts: List[Dict[str, Any]] = field(default_factory=list)
    discrepancies: List[Dict[str, Any]] = field(default_factory=list)
    terms: Dict[str, str] = field(default_factory=dict)
    objectives: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"capability_id": self.capability_id, "values": self.values, "sources": self.sources, "applied": self.applied, "skipped": self.skipped,
                "conflicts": self.conflicts, "discrepancies": self.discrepancies, "terms": self.terms, "objectives": self.objectives,
                "convention_entries": [c["entry_id"] for c in self.conventions]}


def _type_ok(k: ContextKey, v: Any) -> bool:
    if k.type == "string":
        ok = isinstance(v, str)
    elif k.type == "integer":
        ok = isinstance(v, int) and not isinstance(v, bool)
    elif k.type == "number":
        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
    elif k.type == "boolean":
        ok = isinstance(v, bool)
    elif k.type == "string_list":
        ok = isinstance(v, list) and all(isinstance(x, str) for x in v)
    else:
        ok = isinstance(v, dict)
    if not ok:
        return False
    if k.choices and v not in k.choices:
        return False
    if k.type in ("integer", "number"):
        if k.minimum is not None and v < k.minimum:
            return False
        if k.maximum is not None and v > k.maximum:
            return False
    return True


def _strictness(k: ContextKey, v: Any) -> float:
    """Higher = stricter, for a constraint."""
    if k.restrictive == "min":
        return -float(v)
    if k.restrictive == "max":
        return float(v)
    if k.restrictive == "true":
        return 1.0 if v else 0.0
    return 0.0


def _in_scope(e: Entry, app_id: str, workflow_id: str) -> bool:
    return e.level == "global" or (e.level == "app" and bool(app_id) and e.ref == app_id) or (e.level == "workflow" and bool(workflow_id) and e.ref == workflow_id)


def _skip(res: Resolution, e: Entry, reason: str, detail: str = "") -> None:
    res.skipped.append({"entry_id": e.id, "key": e.key, "kind": e.kind, "level": e.level, "ref": e.ref, "reason": reason, **({"detail": detail} if detail else {})})


def resolve(support: ContextSupport, entries: Iterable[Entry], *, app_id: str = "", workflow_id: str = "", facts: Mapping[str, Any] = {}) -> Resolution:
    res = Resolution(capability_id=support.capability_id)
    by_key: Dict[str, List[Entry]] = {}
    roots = {k.key.split(_NS_SEP, 1)[0] for k in support.keys}

    for e in entries:
        if not e.enabled:
            continue
        if not _in_scope(e, app_id, workflow_id):
            continue
        if e.kind == "term":
            if support.terms:
                res.terms[e.key.lower()] = str(e.value)
                res.applied.append({"entry_id": e.id, "key": e.key, "kind": "term", "level": e.level, "ref": e.ref, "value": e.value, "effect": "read as: " + str(e.value)})
            continue
        if e.kind == "note":
            res.notes.append({"entry_id": e.id, "text": e.text or str(e.value or "")})
            continue
        decl = support.key(e.key) if e.key else None
        if decl is None:
            if e.key and e.key.split(_NS_SEP, 1)[0] in roots:
                _skip(res, e, "unknown_key", "this workflow does not use that key")
            continue
        if decl.role == "fact":
            ev = facts.get(e.key)
            if ev is not None and ev != e.value:
                res.discrepancies.append({"key": e.key, "entry_id": e.id, "you_said": e.value, "evidence_says": ev})
                _skip(res, e, "contradicted_by_evidence", "the application's own record says otherwise; evidence wins")
            else:
                _skip(res, e, "fact_not_settable", "this is read from the application, not set by you")
            continue
        if KIND_ROLE.get(e.kind) != decl.role:
            _skip(res, e, "wrong_kind", f"{e.key} takes a {decl.role}, not a {e.kind}")
            continue
        if e.level not in decl.scopes:
            _skip(res, e, "scope_not_supported", f"{e.key} cannot be set at the {e.level} level")
            continue
        if decl.role != "convention" and not _type_ok(decl, e.value):
            _skip(res, e, "invalid_value", "the value does not fit what this workflow accepts")
            continue
        if decl.role == "objective":
            res.objectives.append({"entry_id": e.id, "key": e.key, "value": e.value if e.value is not None else e.text, "level": e.level, "ref": e.ref})
        by_key.setdefault(e.key, []).append(e)

    for k in support.keys:
        rows = by_key.get(k.key, [])
        if k.role == "fact":
            continue
        if k.role == "convention":
            ordered = sorted(rows, key=lambda r: (-SPECIFICITY[r.level], -r.updated, r.id))
            for r in ordered:
                res.conventions.append({"entry_id": r.id, "value": r.value, "level": r.level, "ref": r.ref})
                res.applied.append({"entry_id": r.id, "key": r.key, "kind": r.kind, "level": r.level, "ref": r.ref, "value": r.value, "effect": k.effect or k.description})
            continue
        if not rows:
            if k.default is not None:
                res.values[k.key], res.sources[k.key] = k.default, "default"
            continue

        def order(r: Entry):
            s = _strictness(k, r.value) if k.role == "constraint" and k.restrictive else 0.0
            return (-SPECIFICITY[r.level], -s, -r.updated, r.id)

        ordered = sorted(rows, key=order)
        win = ordered[0]
        res.values[k.key], res.sources[k.key] = win.value, win.id
        res.applied.append({"entry_id": win.id, "key": k.key, "kind": win.kind, "level": win.level, "ref": win.ref, "value": win.value, "effect": k.effect or k.description})
        same = [r for r in ordered if r.level == win.level and r.ref == win.ref]
        if len({json.dumps(r.value, sort_keys=True) for r in same}) > 1:
            res.conflicts.append({"key": k.key, "level": win.level, "ref": win.ref, "entry_ids": [r.id for r in same], "in_force": win.id,
                                  "why": ("the stricter value wins" if k.role == "constraint" and k.restrictive else "the newer entry wins")})
        for r in ordered[1:]:
            _skip(res, r, "overridden", "a more specific or stricter entry of yours was applied instead" if r.id not in {x.id for x in same} else "another entry at the same level won")
    return res

