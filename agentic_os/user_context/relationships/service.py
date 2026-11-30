"""Relationship memory: what the person chose to let the app remember about how they work, kept in graphs only they own.

Four categories (``vocabulary.CATEGORIES``), each OFF until the person turns it on, each its own graph scope of kind ``user_memory``: its own file, its own
retention. This is a different thing from a session-document graph (``agentic_os.knowledge.session_graphs``), which derives from documents the person
registered, lives in a private temporary directory and ends with its registration, the session or the app. User memory lives in the person's own data folder
next to the context file, survives restarts and ends only when the person deletes it or its retention lapses. Neither ever touches the other.

What is guaranteed (and tested): off by default and nothing recorded while off; every recorded edge carries provenance and a retention; a deleted edge, source,
time range, category or everything is gone from the provider's files (a byte scan says so), and a category that is turned off is deleted; a traversal says
whether it was exhaustive (``exact``) and whether every source it depends on was completely extracted (``complete``) and NEVER that an edge is true
(``semantic_verification`` is always ``not_claimed``). What is not: encryption at rest, a secure wipe of the medium, a record of anything that happened while a
category was off, or any claim that what was recorded was the whole of what happened.

Nothing here leaves the machine. Whether a model may be shown any of it is the person's model-endpoint authorization for the ``memory`` category; an agent
reads nothing without the ``memory.read`` grant AND the person's per-agent choice of categories.
"""
from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from agentic_os._platform import files, locks
from agentic_os.user_context.model import ContextError

from . import provider as _prov
from .provider import MemoryUnavailable, provider_of_source
from .vocabulary import (CATEGORIES, CATEGORY_KIND, CATEGORY_TYPES, CATEGORY_WORDS, DEFAULT_RETENTION_DAYS, KINDS, MIN_RETENTION_DAYS, RESTRICTED_PROVIDERS, kind_view, vocabulary)

SCHEMA = "aos.relationship-memory/v1"
SCHEMA_VERSION = 1
CONFIG = "relationship-memory.json"
AUDIT = "relationship-memory-audit.jsonl"
GRAPHS = "graphs"
TENANT = "local"
LEARNING, RESTRICTED = "learning", "restricted_sources"
STORAGE_NOTE = ("Kept in your own user folder, protected by your operating system's file permissions. It is not encrypted. "
                "Deleting removes the files this app keeps; it cannot reach file-system snapshots or backups of your folder.")
GUARANTEES = (
    "Off until you turn a category on; nothing is recorded about anything that happened while it was off.",
    "Every item shows where it came from (the source, its version, who or what recorded it) and when it will be removed.",
    "Deleting an item, a source, a time range, a category or everything removes it from the files this app keeps, and says whether a byte scan found anything left.",
    "A search says whether it looked at everything it could reach (exact) and whether every source it depends on was completely extracted (complete).",
)
NOT_GUARANTEED = (
    "That what is recorded is true or complete as a history of what you did: it holds only what the app recorded while a category was on.",
    "A secure wipe of your disk, or removal from backups and file-system snapshots of your folder.",
    "Encryption at rest.",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class MemoryOff(ContextError):
    """The category is not switched on (or the store is unavailable): nothing was recorded or read."""


def _default_config() -> Dict[str, Any]:
    return {"schema": SCHEMA, "version": SCHEMA_VERSION, "revision": 0,
            "categories": {c: {"enabled": False, "retention_days": DEFAULT_RETENTION_DAYS[c], "enabled_at": "", LEARNING: "excluded", RESTRICTED: "excluded"} for c in CATEGORIES},
            "restricted_providers": sorted(RESTRICTED_PROVIDERS)}


def provider_of(source_id: str) -> str:
    """The provider part of a source id of the form ``<kind>:<provider>[#<binding>]/<id>`` (``local`` when it has none)."""
    return provider_of_source(source_id)[0]


class _Base:
    """Configuration, lifecycle, deletion, retention and portability. Recording and reading are mixed in from ``recorders`` and ``reading``."""

    def __init__(self, directory: "str | Path", *, clock: Optional[Callable[[], datetime]] = None, owner: str = "person", policies: Any = None,
                 app_provider: Optional[Callable[[str], Tuple[str, str]]] = None, evidence_authorized: Optional[Callable[[str], bool]] = None, consent_check: Optional[Callable[[str, str, str, str], bool]] = None):
        """``policies``: how a provider's data-use terms are found: a callable ``provider -> ProviderPolicy or None`` or an iterable of ProviderPolicy objects
        (``runtime_contracts.integration``; only ``.restricted`` and ``.data_use`` are read, so nothing here imports that package). ``app_provider``: ``app id ->
        (provider, binding)`` for the applications a follow-up step wrote to. ``evidence_authorized``: ``source id -> bool``, whether a document or record is
        authorized for this session; without it evidence-backed relationships are refused. ``consent_check``: ``(tenant, subject, channel, purpose) -> bool``, whether consent
        stands for an interaction; when given, nothing derived from an interaction is recorded without it. Memory never imports the consent store: it is told (``consent_revoked``)."""
        self.dir = Path(str(directory))
        self.config_path = self.dir / CONFIG
        self.audit_path = self.dir / AUDIT
        self.graphs_dir = self.dir / GRAPHS
        self._lock_path = self.dir / (CONFIG + ".lock")
        self._clock = clock or _utc_now
        self._owner = owner
        self._provider: Any = None
        self._opened: Dict[str, int] = {}
        self._policy_lookup = self._lookup(policies)
        self._app_provider = app_provider or (lambda app: (app, ""))
        self.evidence_authorized = evidence_authorized
        self.consent_check = consent_check

    @staticmethod
    def _lookup(policies: Any) -> Optional[Callable[[str], Any]]:
        if policies is None:
            return None
        if callable(policies):
            return policies
        table = {p.provider: p for p in policies}
        return table.get

    # ── configuration ────────────────────────────────────────────────────────────────────────────────────
    def _read(self) -> Tuple[Dict[str, Any], str]:
        """(document, state): ``empty`` (nothing chosen yet, everything off), ``ok``, or ``corrupt`` (everything stays off; writes are refused)."""
        if not self.config_path.exists():
            return _default_config(), "empty"
        try:
            doc = json.loads(files.read_regular(self.config_path).decode("utf-8"))
            if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or int(doc.get("version") or 0) > SCHEMA_VERSION:
                raise ValueError("not a relationship-memory file")
            base = _default_config()
            for c in CATEGORIES:
                got = doc.get("categories", {}).get(c, {})
                if not isinstance(got, dict):
                    raise ValueError("bad category")
                base["categories"][c].update({k: got[k] for k in base["categories"][c] if k in got})
                if not isinstance(base["categories"][c]["enabled"], bool) or not isinstance(base["categories"][c]["retention_days"], int):
                    raise ValueError("bad value")
            base["restricted_providers"] = sorted({str(p) for p in doc.get("restricted_providers", [])} | RESTRICTED_PROVIDERS)
            base["revision"] = int(doc.get("revision") or 0)
            return base, "ok"
        except (OSError, ValueError, TypeError, UnicodeDecodeError):
            blank = _default_config()
            return blank, "corrupt"

    def _mutate(self, fn: Callable[[Dict[str, Any]], Any], *, event: str, actor: str, **detail: Any) -> Any:
        files.ensure_private_dir(self.dir)
        with locks.file_lock(str(self._lock_path), timeout=10.0):
            doc, st = self._read()
            if st == "corrupt":
                raise ContextError("store_unavailable", "The relationship-memory settings file cannot be read. Nothing was changed.")
            out = fn(doc)
            doc["revision"] += 1
            files.atomic_write(self.config_path, json.dumps(doc, sort_keys=True, indent=1).encode("utf-8"))
            self.audit(event, actor, **detail)
            return out

    def audit(self, event: str, actor: str = "user", **kw: Any) -> None:
        rec = {"ts": round(self._clock().timestamp(), 3), "event": event, "actor": actor, **{k: v for k, v in kw.items() if isinstance(v, (str, int, float, bool))}}
        try:
            files.locked_append(self.audit_path, json.dumps(rec, sort_keys=True) + "\n")
        except OSError:
            pass                                    # the audit never holds content, and never decides anything

    def config(self) -> Dict[str, Any]:
        return self._read()[0]

    def category(self, cat: str) -> Dict[str, Any]:
        self._check_category(cat)
        return self._read()[0]["categories"][cat]

    def enabled(self, cat: str) -> bool:
        return cat in CATEGORIES and self._read()[0]["categories"][cat]["enabled"]

    def any_enabled(self) -> bool:
        return any(c["enabled"] for c in self._read()[0]["categories"].values())

    def enabled_categories(self) -> List[str]:
        doc = self._read()[0]
        return [c for c in CATEGORIES if doc["categories"][c]["enabled"]]

    @staticmethod
    def _check_category(cat: Any) -> None:
        if cat not in CATEGORIES:
            raise ContextError("bad_category", f"Choose one of: {', '.join(CATEGORIES)}.")

    # ── availability and the provider ────────────────────────────────────────────────────────────────────
    def availability(self) -> Tuple[bool, str]:
        try:
            _prov.load()
            return True, ""
        except MemoryUnavailable as e:
            return False, str(e)

    def _graph(self):
        return _prov.load()

    def _p(self):
        """The provider over this person's graph directory (created ``0700`` on first use)."""
        if self._provider is None:
            files.ensure_private_dir(self.dir)
            self._provider = _prov.make(self.graphs_dir, vocabulary(), self._clock)
        return self._provider

    def _scope(self, cat: str, days: Optional[int] = None):
        g = self._graph()
        d = days if days is not None else self.category(cat)["retention_days"]
        return g.GraphScope(TENANT, g.ScopeKind.USER_MEMORY, owner=f"{self._owner}/{cat}", retention=g.Retention(d * 86_400, g.DeletionSemantics.PURGE))

    def _ready(self, cat: str):
        """(provider, scope) for a category that is on, with its store open; :class:`MemoryOff` otherwise."""
        self._check_category(cat)
        ok, why = self.availability()
        if not ok:
            raise MemoryOff("unavailable", why)
        c = self.category(cat)
        if not c["enabled"]:
            raise MemoryOff("category_off", f"'{cat}' is not turned on, so nothing is recorded or read.")
        p, scope = self._p(), self._scope(cat)
        if self._opened.get(cat) != c["retention_days"]:
            try:
                p.open_scope(scope)
            except self._graph().errors.ScopeError:
                p.set_retention(scope, scope.retention)                 # the settings are the person's choice; the store follows them
                p.open_scope(scope)
            self._opened[cat] = c["retention_days"]
        self._enforce_provider_limits(cat, p, scope, c["retention_days"])
        return p, scope

    # ── provider terms: data-use class, retention limit, learning and embeddings ─────────────────────────
    def policy_for(self, provider: str) -> Any:
        try:
            return self._policy_lookup(provider) if self._policy_lookup is not None and provider not in ("", "local") else None
        except Exception:                                    # noqa: BLE001
            return None

    def provider_restricted(self, provider: str) -> bool:
        pol = self.policy_for(provider)
        if pol is not None:
            return bool(getattr(pol, "restricted", False))
        return provider in set(self.config()["restricted_providers"])

    def _data_use(self, cat: str, provider: str) -> Any:
        """The provider's data-use terms for the class this category's kind falls under, or None (no provider terms known, or a kind with no provider data)."""
        pol, cls = self.policy_for(provider), KINDS[CATEGORY_KIND[cat]]["data_class"]
        if pol is None or not cls:
            return None
        return next((d for d in getattr(pol, "data_use", ()) if getattr(d.data_class, "value", d.data_class) == cls), None)

    def provider_limit_days(self, cat: str, provider: str) -> Optional[int]:
        """The provider's own retention limit for this kind of data (None: no limit; 0: the provider forbids keeping it)."""
        d = self._data_use(cat, provider)
        return None if d is None else d.retention_days

    def use_allowed(self, cat: str, provider: str, use: str) -> bool:
        """May an item of ``cat`` from ``provider`` feed ``learning`` or an ``embedding`` index? Default NO. Needs the person's setting for the category and, for a provider
        with known terms, that its policy allows learning for that data class; a restricted provider also needs the person's explicit ``restricted_sources`` setting."""
        if use not in ("learning", "embedding"):
            raise ValueError("use is 'learning' or 'embedding'")
        cfg = self.category(cat)
        if cfg[LEARNING] != "allowed":
            return False
        restricted = self.provider_restricted(provider)
        if restricted and cfg[RESTRICTED] != "allowed":
            return False
        if provider in ("", "local"):
            return True
        pol = self.policy_for(provider)
        if pol is None:
            return True                                    # no terms known for this provider: the person's own settings (checked above) decide
        d = self._data_use(cat, provider) if use == "learning" else next((x for x in getattr(pol, "data_use", ()) if getattr(x.data_class, "value", x.data_class) == "embeddings"), None)
        return bool(d is not None and d.learning_allowed and not (use == "embedding" and getattr(d, "retention_days", None) == 0))

    def retention_for_recording(self, cat: str, provider: str) -> Optional[str]:
        """A reason NOT to record an item from this provider (its terms say do not retain), else None."""
        lim = self.provider_limit_days(cat, provider)
        return "provider_forbids_retention" if lim == 0 else None

    def _enforce_provider_limits(self, cat: str, p: Any, scope: Any, category_days: int) -> int:
        """Remove, before anything reads, items older than their provider's own retention limit (shorter than the category's)."""
        if self._policy_lookup is None:
            return 0
        n = 0
        now_us = self._graph().us(self._graph().format_ts(self._clock()))
        for prov in {provider_of_source(s)[0] for s in p.source_ids(scope)}:
            lim = self.provider_limit_days(cat, prov)
            if lim is not None and lim < category_days:
                n += len(self._cascading(cat, lambda prov=prov, lim=lim: p.delete_edges(scope, provider=prov, provider_older_than_us=now_us - lim * 86_400_000_000)["edge_ids"]))
        if n:
            self.audit("expire_provider_limit", "system", category=cat, edges_removed=n)
        return n

    def _cascading(self, cat: str, fn: Callable[[], Any]) -> Any:
        """Run a removal in ``cat``; then remove the learned observations that cited a source this removal left with no edge (a derived hint never outlives its evidence)."""
        if cat == "runtime_learning" or not self.enabled("runtime_learning") or not self.availability()[0]:
            return fn()
        p, scope = self._p(), self._scope(cat)
        before = set(p.source_ids(scope)) if self._has_store(cat) else set()
        out = fn()
        gone = before - (set(p.source_ids(scope)) if self._has_store(cat) else set())
        if gone:
            lp, ls = self._ready("runtime_learning")
            for src in sorted(gone):
                r = lp.delete_edges(ls, locator=src)
                if r["edge_ids"]:
                    self.audit("cascade", "system", category="runtime_learning", edges_removed=len(r["edge_ids"]))
        return out

    def _has_store(self, cat: str) -> bool:
        return self.graphs_dir.exists() and bool(self._p().remnants(self._scope(cat)))

    # ── turn on, turn off, retention, data use ───────────────────────────────────────────────────────────
    def enable(self, cat: str, *, retention_days: Optional[int] = None, actor: str = "user") -> Dict[str, Any]:
        self._check_category(cat)
        ok, why = self.availability()
        if not ok:
            raise MemoryOff("unavailable", why)
        days = self._days(retention_days, cat) if retention_days is not None else None

        def fn(doc):
            c = doc["categories"][cat]
            c["enabled"] = True
            c["enabled_at"] = self._clock().strftime("%Y-%m-%dT%H:%M:%SZ")
            if days is not None:
                c["retention_days"] = days
            return dict(c)
        out = self._mutate(fn, event="enable", actor=actor, category=cat)
        self._ready(cat)
        return out

    def disable(self, cat: str, *, actor: str = "user") -> Dict[str, Any]:
        """Turn a category off and DELETE what it held, verified. Without a usable graph store the category is still turned off, and the result says that
        nothing could be removed or verified."""
        self._check_category(cat)
        removed = self._cascading(cat, lambda: self._erase(cat))
        def fn(doc):
            doc["categories"][cat]["enabled"] = False
        self._mutate(fn, event="disable", actor=actor, category=cat, edges_removed=removed["edges_removed"], verified=removed["verified"])
        return {"category": cat, "enabled": False, **removed}

    @staticmethod
    def _days(v: Any, cat: str = "preferences") -> int:
        top = KINDS[CATEGORY_KIND[cat]]["max_retention_days"]
        if isinstance(v, bool) or not isinstance(v, int) or not MIN_RETENTION_DAYS <= v <= top:
            raise ContextError("bad_retention", f"Retention for this kind of memory is a whole number of days from {MIN_RETENTION_DAYS} to {top}.")
        return v

    def set_retention(self, cat: str, days: Any, *, actor: str = "user") -> Dict[str, Any]:
        """Change how long this category keeps things. A shorter period removes what is older than it now."""
        self._check_category(cat)
        days = self._days(days, cat)
        before = self.category(cat)["retention_days"]
        if self.enabled(cat):
            p, scope = self._ready(cat)
            p.set_retention(scope, self._scope(cat, days).retention)
        self._mutate(lambda doc: doc["categories"][cat].__setitem__("retention_days", days), event="retention", actor=actor, category=cat, days=days, was=before)
        removed = 0
        if self.enabled(cat):
            self._opened.pop(cat, None)
            p, scope = self._ready(cat)
            removed = self._cascading(cat, lambda: p.expire(scope).edges_removed)
            p.purge_orphans(scope)
        return {"category": cat, "retention_days": days, "removed_by_new_retention": removed}

    def set_data_use(self, cat: str, *, learning: Optional[str] = None, restricted_sources: Optional[str] = None, actor: str = "user") -> Dict[str, Any]:
        self._check_category(cat)
        for name, v in ((LEARNING, learning), (RESTRICTED, restricted_sources)):
            if v is not None and v not in ("excluded", "allowed"):
                raise ContextError("bad_value", f"{name} is 'excluded' or 'allowed'.")

        def fn(doc):
            c = doc["categories"][cat]
            if learning is not None:
                c[LEARNING] = learning
            if restricted_sources is not None:
                c[RESTRICTED] = restricted_sources
            return {LEARNING: c[LEARNING], RESTRICTED: c[RESTRICTED]}
        return {"category": cat, **self._mutate(fn, event="data_use", actor=actor, category=cat)}

    # ── removal ──────────────────────────────────────────────────────────────────────────────────────────
    def _erase(self, cat: str) -> Dict[str, Any]:
        """Drop a category's whole store and check that nothing of it remains."""
        ok, why = self.availability()
        if not ok or not (self.graphs_dir.exists()):
            return {"edges_removed": 0, "nodes_removed": 0, "remnants": [], "verified": ok, "note": "" if ok else "The graph store is not available, so nothing was removed or checked."}
        p, scope = self._p(), self._scope(cat)
        res = p.drop(scope)
        rem = list(p.remnants(scope))
        self._opened.pop(cat, None)
        g = self._graph()
        good = res.status in (g.DropStatus.DROPPED, g.DropStatus.NONE) and not rem
        return {"edges_removed": res.edges_removed, "nodes_removed": res.nodes_removed, "remnants": rem, "verified": bool(good),
                "note": "" if good else (res.reason or "Files of this category remain.")}

    def erase_all(self, *, actor: str = "user") -> Dict[str, Any]:
        """"Remove everything" for relationship memory: every category's graph, the settings (everything off again), verified. Does not need the graph
        package: whatever is left in the graph directory is removed as files."""
        totals = {"edges_removed": 0, "nodes_removed": 0}
        for cat in CATEGORIES:
            r = self._erase(cat)
            totals["edges_removed"] += r["edges_removed"]
            totals["nodes_removed"] += r["nodes_removed"]
        if self._provider is not None:
            try:
                self._provider.close()
            except Exception:                                    # noqa: BLE001
                pass
        self._provider, self._opened = None, {}
        shutil.rmtree(self.graphs_dir, ignore_errors=True)
        left = sorted(p.name for p in self.graphs_dir.iterdir()) if self.graphs_dir.exists() else []
        try:
            self._mutate(lambda doc: doc.update(_default_config_keep(doc)), event="erase_all", actor=actor, edges_removed=totals["edges_removed"], remnants=len(left))
        except ContextError:
            self.config_path.unlink(missing_ok=True)
        return {**totals, "remnants": left, "verified": not left, "categories_off": True}

    def delete(self, cat: str, *, edge_id: str = "", source_id: str = "", recorded_from: str = "", recorded_to: str = "", everything: bool = False,
               actor: str = "user") -> Dict[str, Any]:
        """Delete from one category by exactly one selector, and report whether a byte scan of its files still finds what was removed."""
        chosen = [bool(edge_id), bool(source_id), bool(recorded_from or recorded_to), bool(everything)]
        if sum(chosen) != 1:
            raise ContextError("bad_selector", "Name one thing to delete: an item, a source, a time range, or everything in the category.")
        p, scope = self._ready(cat)
        g = self._graph()
        if everything:
            r = self._cascading(cat, lambda: self._erase(cat))
            self._ready(cat)                                     # still on: a fresh, empty store
            self.audit("delete", actor, category=cat, selector="everything", edges_removed=r["edges_removed"], verified=r["verified"])
            return {"category": cat, "selector": "everything", **r}
        lo = hi = None
        try:
            if recorded_from:
                lo = g.us(g.normalize_ts(recorded_from, "from"))
            if recorded_to:
                hi = g.us(g.normalize_ts(recorded_to, "to"))
        except g.errors.GraphContractError as e:
            raise ContextError("bad_time", f"A time range uses UTC instants like 2026-01-31T12:00:00Z ({str(e)[:80]}).") from None
        if lo is not None and hi is not None and hi <= lo:
            raise ContextError("bad_time", "The end of a time range is after its start.")
        if edge_id and p.get_edge(scope, edge_id) is None:
            return {"category": cat, "selector": "item", "edges_removed": 0, "nodes_removed": 0, "remnants": [], "verified": True, "note": "No such item."}
        # what a scan must not find afterwards: the ids and the text of what is removed
        before = {e.id: (e, sl, dl) for e, sl, dl in p.list_edges(scope, limit=500)[0]} if (edge_id or source_id) else {}
        res = self._cascading(cat, lambda: p.delete_edges(scope, edge_ids=(edge_id,) if edge_id else (), source_id=source_id, recorded_from_us=lo, recorded_to_us=hi))
        needles = list(res["edge_ids"]) + list(res["node_labels"])
        for eid in res["edge_ids"]:
            if eid in before:
                needles += [before[eid][0].provenance.evidence_span.locator]
        still = p.present_strings(scope)
        found = list(p.scan_for_remnants(scope, [n for n in needles if n not in still])) + self.scan_directory([n for n in needles if n not in still])
        self.audit("delete", actor, category=cat, selector="item" if edge_id else ("source" if source_id else "range"), edges_removed=len(res["edge_ids"]), verified=not found)
        return {"category": cat, "selector": "item" if edge_id else ("source" if source_id else "range"), "edges_removed": len(res["edge_ids"]),
                "nodes_removed": len(res["node_refs"]), "coverage_removed": res["coverage"], "remnants": found, "verified": not found, "note": ""}

    # ── consent: revoking it removes what was derived from that interaction ──────────────────────────────
    @staticmethod
    def subject_digest(tenant: str, subject: str) -> str:
        """How an interaction's subject is held: a digest of the tenant and the subject exactly as the consent store spells it (normalized), never the subject itself."""
        import hashlib
        return hashlib.sha256(f"{tenant}\x1f{subject}".encode("utf-8")).hexdigest()[:16]

    def interaction_suffix(self, interaction: Optional[Mapping[str, Any]]) -> str:
        """The part of a source id that ties an item to an interaction (``~<subject digest>.<channel>.<purpose>``), or "" for none. Refuses an interaction whose consent does not stand."""
        if not interaction:
            return ""
        import re as _re
        tenant, subject, channel, purpose = (str(interaction.get(k) or d) for k, d in (("tenant", "local"), ("subject", ""), ("channel", ""), ("purpose", "")))
        if not subject or not all(_re.fullmatch(r"[a-z][a-z0-9_-]{0,40}", x) for x in (channel, purpose)):
            raise ContextError("bad_interaction", "An interaction names its subject, a channel and a purpose (lower-case words).")
        if self.consent_check is not None and not self.consent_check(tenant, subject, channel, purpose):
            raise ContextError("consent_not_granted", "Consent does not stand for that interaction, so nothing derived from it was recorded.")
        return f"~{self.subject_digest(tenant, subject)}.{channel}.{purpose}"

    def consent_revoked(self, tenant: str, subject: str, channel: str = "*", purpose: str = "*", *, actor: str = "consent", source: str = "") -> Dict[str, Any]:
        """Consent (or, with ``*``, every channel or purpose) was revoked for a subject: remove every item derived from those interactions, in every category, with the learned notes that
        cited them, and check the files. Called by whoever holds the consent store; this module never imports it and never reads it back. Deletion, not disabling: the retention rules
        for a revoked interaction are 'do not keep'."""
        digest = self.subject_digest(tenant, subject)
        removed: Dict[str, int] = {}
        needles: List[str] = []
        if self.availability()[0] and self.graphs_dir.exists():
            for cat in self.enabled_categories():
                p, scope = self._ready(cat)
                res = self._cascading(cat, lambda: p.delete_edges(scope, interaction=(digest, channel, purpose)))
                if res["edge_ids"]:
                    removed[cat] = len(res["edge_ids"])
                    needles += list(res["edge_ids"]) + list(res["node_labels"])
        found = self.scan_directory(needles)
        self.audit("consent_revoked", actor, subject=digest, channel=channel, purpose=purpose, edges_removed=sum(removed.values()), source=str(source)[:80], verified=not found)
        return {"edges_removed": removed, "remnants": found, "verified": not found}

    # ── a registration ends: what was derived from its documents ends with it ────────────────────────────
    def source_revoked(self, source_id: str, *, actor: str = "registration") -> Dict[str, Any]:
        """The authorization of a registered document source ended (removed, signed out, expired, shut down): delete the evidence-backed items derived from it, the learned notes that
        cite them, and check the files. What stays: what the person wrote (user-declared), episodic records of events (ids only, nothing from the document), and anything they
        imported and switched on themselves. Never raises."""
        out: Dict[str, Any] = {"edges_removed": 0, "remnants": [], "verified": True}
        try:
            cat = "evidence_relationships"
            if not (self.enabled(cat) and self.availability()[0] and self.graphs_dir.exists()):
                return out
            p, scope = self._ready(cat)
            res = self._cascading(cat, lambda: p.delete_edges(scope, document_source=source_id))
            if res["edge_ids"]:
                found = self.scan_directory(list(res["edge_ids"]) + list(res["node_labels"]))
                out = {"edges_removed": len(res["edge_ids"]), "remnants": found, "verified": not found}
                self.audit("source_revoked", actor, edges_removed=len(res["edge_ids"]), verified=not found)
        except Exception:                                    # noqa: BLE001
            return {**out, "verified": False}
        return out

    def purge_unauthorized_evidence(self) -> int:
        """Evidence-backed items whose source is not authorized NOW (the app restarted, the session ended while it was not running) are removed. Items the person imported stay."""
        cat, n = "evidence_relationships", 0
        try:
            if not (self.enabled(cat) and self.availability()[0] and self.graphs_dir.exists()):
                return 0
            p, scope = self._ready(cat)
            check = self.evidence_authorized
            for src in p.evidence_sources(scope):
                if check is None or not check(src.split("~")[0]):
                    n += self.source_revoked(src, actor="restart")["edges_removed"]
        except Exception:                                    # noqa: BLE001
            return n
        return n

    def scan_directory(self, needles: Iterable[str]) -> List[str]:
        """Names of files ANYWHERE under this memory's folder (graphs, their write-ahead logs, the settings, the audit, anything an export or backup step might have left) that
        still contain any of ``needles``. The app makes no copy of a graph itself; a file you saved from an export is yours and outside this folder."""
        wanted = [n.encode("utf-8") for n in needles if n and len(n) >= 4]
        found: List[str] = []
        if not wanted or not self.dir.exists():
            return found
        for f in sorted(self.dir.rglob("*")):
            if f.is_file():
                try:
                    data = f.read_bytes()
                except OSError:
                    continue
                if any(n in data for n in wanted):
                    found.append(str(f.relative_to(self.dir)))
        return found

    def sweep(self) -> Dict[str, int]:
        """Physically remove what has outlived its retention, in every category that is on. Expired items are invisible to reads before this runs."""
        out: Dict[str, int] = {}
        if not self.any_enabled() or not self.availability()[0]:
            return out
        self.purge_unauthorized_evidence()
        for cat in self.enabled_categories():
            try:
                p, scope = self._ready(cat)
                n = self._cascading(cat, lambda: p.expire(scope).edges_removed)
                p.purge_orphans(scope)
                if n:
                    out[cat] = n
                    self.audit("expire", "system", category=cat, edges_removed=n)
            except (MemoryOff, MemoryUnavailable):
                continue
        return out

    # ── portability (aos.graph-pack/v1; imports arrive disabled) ─────────────────────────────────────────
    def export_pack(self, cat: str) -> Dict[str, Any]:
        p, scope = self._ready(cat)
        pack = p.export_pack(scope)
        return {"schema": "aos.relationship-memory-pack/v1", "category": cat, "manifest": dict(pack.manifest), "nodes": list(pack.node_lines), "edges": list(pack.edge_lines),
                "note": "Exported items are claims. Importing them elsewhere brings them in switched off, with no coverage: they are never reported as complete."}

    def _parse_pack(self, cat: str, doc: Any):
        g = self._graph()
        if not isinstance(doc, dict) or doc.get("schema") != "aos.relationship-memory-pack/v1" or not isinstance(doc.get("manifest"), dict) \
                or not isinstance(doc.get("nodes"), list) or not isinstance(doc.get("edges"), list) or not all(isinstance(x, str) for x in doc["nodes"] + doc["edges"]):
            raise ContextError("bad_pack", "That is not a relationship-memory pack.")
        if len(doc["edges"]) > 5000 or len(doc["nodes"]) > 10000:
            raise ContextError("too_large", "A pack holds at most 5,000 items to import at once.")
        if doc.get("category") != cat:
            raise ContextError("wrong_category", f"This pack is from '{doc.get('category')}', not '{cat}'.")
        pack = g.GraphPack(doc["manifest"], tuple(doc["nodes"]), tuple(doc["edges"]))
        try:
            nodes, edges = pack.verify()
        except g.errors.GraphContractError as e:
            raise ContextError("bad_pack", f"The pack is damaged or altered: {str(e)[:120]}") from None
        return pack, nodes, edges

    def review_import(self, cat: str, doc: Any) -> Dict[str, Any]:
        """What importing would bring in. Writes nothing."""
        self._check_category(cat)
        ok, why = self.availability()
        if not ok:
            raise MemoryOff("unavailable", why)
        _, nodes, edges = self._parse_pack(cat, doc)
        vocab, allowed = vocabulary(), set(CATEGORY_TYPES[cat])
        refused: List[Dict[str, str]] = []
        for e in edges:
            try:
                name = vocab.resolve(e.relation_type).name
                if name not in allowed:
                    refused.append({"id": e.id, "reason": f"{name} does not belong in '{cat}'"})
            except Exception as ex:                                # noqa: BLE001
                refused.append({"id": e.id, "reason": str(ex)[:100]})
        return {"category": cat, "nodes": len(nodes), "edges": len(edges), "refused": refused, "relation_types": sorted({e.relation_type for e in edges}),
                "sources": sorted({e.provenance.source_id for e in edges})[:50], "arrive_as": "disabled", "coverage": "not transferred: imported items are never reported as complete",
                "category_on": self.enabled(cat)}

    def import_pack(self, cat: str, doc: Any, *, actor: str = "user") -> Dict[str, Any]:
        p, scope = self._ready(cat)
        review = self.review_import(cat, doc)
        if review["refused"]:
            raise ContextError("refused_types", f"The pack holds {len(review['refused'])} item(s) that do not belong in '{cat}'; nothing was imported.")
        pack, _, _ = self._parse_pack(cat, doc)
        res = p.import_pack(scope, pack)
        self.audit("import", actor, category=cat, edges=res.edges_imported, rejected=len(res.rejected))
        return {"category": cat, "imported_edges": res.edges_imported, "imported_nodes": res.nodes_imported, "already_present": res.already_present,
                "rejected": [{"id": i, "reason": r[:120]} for i, r in res.rejected], "arrived_as": res.arrived_as, "edge_ids": list(res.edge_ids), "pack_digest": res.pack_digest,
                "message": "Imported items arrive switched off. Review them and switch on the ones you want."}

    def activate(self, cat: str, ids: Sequence[str], *, reason: str, actor: str = "user") -> Dict[str, Any]:
        p, scope = self._ready(cat)
        if not isinstance(reason, str) or not reason.strip():
            raise ContextError("reason_required", "Say why you are switching these on.")
        res = p.activate(scope, list(ids), reason=reason[:200])
        self.audit("activate", actor, category=cat, activated=len(res.activated))
        return {"category": cat, "activated": list(res.activated), "already_active": list(res.already_active), "unknown": list(res.unknown)}

    # ── state ────────────────────────────────────────────────────────────────────────────────────────────
    def state(self) -> Dict[str, Any]:
        ok, why = self.availability()
        doc, st = self._read()
        if ok and st == "ok":
            self.sweep()
        cats = []
        for c in CATEGORIES:
            cfg = doc["categories"][c]
            counts: Dict[str, int] = {"edges": 0, "disabled_edges": 0, "nodes": 0}
            if ok and cfg["enabled"]:
                try:
                    p, scope = self._ready(c)
                    s = p.stats(scope)
                    counts = {"edges": s.edges, "disabled_edges": s.disabled_edges, "nodes": s.nodes}
                except (MemoryOff, MemoryUnavailable):
                    pass
            cats.append({"category": c, "words": CATEGORY_WORDS[c], "enabled": cfg["enabled"], "retention_days": cfg["retention_days"], "default_retention_days": DEFAULT_RETENTION_DAYS[c],
                         "deletion": "purge", "data_use": {LEARNING: cfg[LEARNING], RESTRICTED: cfg[RESTRICTED]}, "enabled_at": cfg["enabled_at"], **counts,
                         "relation_types": list(CATEGORY_TYPES[c]), **kind_view(c)})
        return {"schema": SCHEMA, "available": ok, "reason": why, "settings_state": st, "default": "off", "categories": cats, "location": str(self.dir),
                "restricted_providers": doc["restricted_providers"], "kinds": {k: {"authority": v["authority"], "authority_words": v["authority_words"], "deletion_words": v["deletion_words"], "default_retention_days": v["retention_days"], "max_retention_days": v["max_retention_days"], "categories": list(v["categories"])} for k, v in KINDS.items()}, "storage_note": STORAGE_NOTE, "guarantees": list(GUARANTEES), "not_guaranteed": list(NOT_GUARANTEED),
                "semantic_verification": "not_claimed", "leaves_this_computer": False}

    def close(self) -> None:
        if self._provider is not None:
            try:
                self._provider.close()
            finally:
                self._provider, self._opened = None, {}


def _default_config_keep(doc: Dict[str, Any]) -> Dict[str, Any]:
    d = _default_config()
    d["revision"] = doc.get("revision", 0)
    return d
