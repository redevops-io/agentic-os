"""Principal-scoped holding of HubSpot data: cached records, retrieved context, derived artifacts and execution receipts.

The rule (HubSpot's user-level requirement, docs/connectors/hubspot-authorization-terms.md rows 11-12): data a user-level token returned is data THAT
USER may see. If it is cached, summarized, put into a prompt or turned into a proposal, it must not reach anyone who could not have read it from
HubSpot. So every object held here carries a :class:`PrincipalTag` (the person, the tenant, the connection, and the access basis where known), and:

  * ``get`` serves an entry to the SAME principal on the SAME connection, or to a principal whose access is PROVABLY equal or greater
    (:meth:`AccessBasis.covers`: same portal, both user-level, the reader's record scope is known to be "all", the reader's scopes include the
    entry's). Anything else is a denial that says nothing about the entry (not even whether it exists);
  * a derived artifact is tagged with the reader who derived it, after every input was read through ``get`` (so a derivation can never launder
    another person's data into one's own tag);
  * an entry is held for ``retention_class: session`` at most, and ``put`` asks the provider data-use gate first (HubSpot's B.6 allows only
    "reasonable and lawful periods"; ``provider_data_use.yaml`` caps ``retention_persistent_copy`` at ``session``);
  * receipts held here carry ids, digests and verdicts, never field values; they are principal-scoped like everything else, because even an id
    tells a reader that a record exists;
  * nothing in this module enumerates entries across principals, and nothing here is a learning corpus: ``DataUseGate.check_learning`` denies every
    HubSpot-labelled value (provider_data_use.yaml: ``runtime_adaptive_learning`` and ``model_training_fine_tuning`` PROHIBITED), and a value derived from one.

"Provable" is deliberately narrow. HubSpot permissions have more dimensions than "all" and "owned" (teams, unassigned records, field-level and
sensitive-property access); until the live qualification maps them, only a reader known to see the whole portal's records is taken to cover another,
and "unknown" covers nobody. When in doubt the answer is no, and the caller re-reads from HubSpot with the reader's own token.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

KIND_RECORD, KIND_CONTEXT, KIND_DERIVED, KIND_RECEIPT, KIND_EVIDENCE = "record", "context", "derived", "receipt", "evidence"
KINDS = (KIND_RECORD, KIND_CONTEXT, KIND_DERIVED, KIND_RECEIPT, KIND_EVIDENCE)
#: how long an entry lives (``session`` retention). The provider policy caps retention at ``session``; this is the session's own ceiling.
DEFAULT_TTL_S = 3600.0
RETENTION_CLASS = "session"


def _digest(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(obj, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()[:24]


@dataclass(frozen=True)
class AccessBasis:
    """What the credential behind an entry could see. Ids and enumerations only."""
    mode: str = ""
    hub_id: str = ""
    hubspot_user_id: str = ""
    scopes: Tuple[str, ...] = ()
    record_scope: str = "unknown"          # unknown | owned | team | all

    def digest(self) -> str:
        return _digest({"m": self.mode, "h": self.hub_id, "u": self.hubspot_user_id, "s": sorted(self.scopes), "r": self.record_scope})

    def covers(self, other: "AccessBasis") -> bool:
        """Is this basis PROVABLY at least as wide as ``other``? Only for two user-level bases in one portal, where this one is known to see every record
        and holds every scope the other held. Equal bases (the same user) are handled by the caller's principal check, not here."""
        return (self.mode == other.mode == "USER_LEVEL_OAUTH" and bool(self.hub_id) and self.hub_id == other.hub_id
                and self.record_scope == "all" and other.record_scope in ("owned", "team", "all") and set(other.scopes) <= set(self.scopes))


@dataclass(frozen=True)
class PrincipalTag:
    principal: str
    tenant: str = ""
    connection_id: str = ""
    basis: AccessBasis = field(default_factory=AccessBasis)

    def digest(self) -> str:
        return _digest({"p": self.principal, "t": self.tenant, "c": self.connection_id, "b": self.basis.digest()})

    def serves(self, reader: "PrincipalTag") -> bool:
        """May an entry tagged ``self`` be served to ``reader``?"""
        if not self.principal or not reader.principal:
            return False
        if self.tenant != reader.tenant:
            return False                                           # never across tenants, whatever the access basis says
        if reader.principal == self.principal and reader.connection_id == self.connection_id:
            return True
        return reader.basis.covers(self.basis)

    @classmethod
    def of(cls, connection: Any, principal: Any) -> "PrincipalTag":
        """From a ``HubSpotConnectionRecord`` and an ``EffectivePrincipal`` (the tag is the CONNECTION's owner: the token that fetched the data)."""
        return cls(principal=str(getattr(principal, "id", "") or ""), tenant=str(getattr(connection, "tenant", "") or ""),
                   connection_id=str(getattr(connection, "connection_id", "") or ""),
                   basis=AccessBasis(mode=str(getattr(connection, "authorization_mode", "") or ""), hub_id=str(getattr(connection, "hub_id", "") or ""),
                                     hubspot_user_id=str(getattr(connection, "hubspot_user_id", "") or ""), scopes=tuple(getattr(connection, "scopes", ()) or ()),
                                     record_scope=str(getattr(connection, "record_scope", "unknown") or "unknown")))


@dataclass
class _Entry:
    kind: str
    key: str
    value: Any = field(repr=False)
    tag: PrincipalTag
    label: Any = None
    created: float = 0.0
    expires: float = 0.0
    inputs: Tuple[Tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PurgeReport:
    principal: str
    connection_id: str
    removed: Dict[str, int]
    remaining: int

    @property
    def total(self) -> int:
        return sum(self.removed.values())


class PrincipalStoreError(PermissionError):
    pass


class PrincipalScopedStore:
    """In-memory (session) store. ``gate``: a ``DataUseGate``; when given, ``put`` is a ``check_persist`` at retention class ``session`` and a denial
    stores nothing. ``clock`` is injectable."""

    def __init__(self, *, gate: Any = None, clock: Callable[[], float] = time.time, ttl_s: float = DEFAULT_TTL_S, store_id: str = "hubspot-principal-store") -> None:
        self._gate, self._clock, self._ttl, self._id = gate, clock, float(ttl_s), store_id
        self._d: Dict[Tuple[str, str, str], _Entry] = {}      # (kind, key, tag digest) -> entry: two principals' entries under one key never collide
        self._lock = threading.RLock()
        self.denied_reads = 0                                  # a count only: a denial records no key, no principal, no content

    # ── write ───────────────────────────────────────────────────────────────────────────────────────────────
    def put(self, kind: str, key: str, value: Any, tag: PrincipalTag, *, label: Any = None, ttl_s: Optional[float] = None,
            inputs: Sequence[Tuple[str, str]] = (), conditions: Iterable[str] = ()) -> None:
        """``conditions``: what the caller attests to the data-use gate (``DataUseContext.conditions()``): the store attests nothing of its own."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        if not tag.principal:
            raise PrincipalStoreError("an entry needs a principal: nothing is held without an owner")
        if self._gate is not None and kind != KIND_RECEIPT:
            subject = label if label is not None else value
            self._gate.require(self._gate.check_persist(subject, retention_class=RETENTION_CLASS, store_id=self._id, conditions=conditions,
                                                        point=f"principal-store:{kind}"))
        now = self._clock()
        with self._lock:
            self._d[(kind, key, tag.digest())] = _Entry(kind, key, value, tag, label, now, now + (self._ttl if ttl_s is None else float(ttl_s)), tuple(inputs))

    # ── read ────────────────────────────────────────────────────────────────────────────────────────────────
    def get(self, kind: str, key: str, reader: PrincipalTag) -> Optional[Any]:
        """The value, or None. None means "not available to you": it does not say whether an entry exists for anyone else."""
        e = self._find(kind, key, reader)
        if e is None:
            return None
        return e.value

    def get_entry(self, kind: str, key: str, reader: PrincipalTag) -> Optional[_Entry]:
        return self._find(kind, key, reader)

    def _find(self, kind: str, key: str, reader: PrincipalTag) -> Optional[_Entry]:
        now = self._clock()
        with self._lock:
            self._sweep(now)
            hit: Optional[_Entry] = None
            denied = False
            for (k, kk, _), e in self._d.items():
                if k != kind or kk != key:
                    continue
                if e.tag.serves(reader):
                    # the reader's OWN entry wins over one it merely covers
                    if hit is None or (e.tag.principal == reader.principal and hit.tag.principal != reader.principal):
                        hit = e
                else:
                    denied = True
            if hit is None and denied:
                self.denied_reads += 1
            return hit

    def visible(self, kind: str, reader: PrincipalTag) -> List[Tuple[str, Any]]:
        """Every (key, value) of this kind the reader may be served; an entry the reader may not see is not listed and not counted."""
        now = self._clock()
        with self._lock:
            self._sweep(now)
            return [(e.key, e.value) for e in self._d.values() if e.kind == kind and e.tag.serves(reader)]

    def derive(self, key: str, transform: str, value_fn: Callable[[Dict[Tuple[str, str], Any]], Any], inputs: Sequence[Tuple[str, str]], reader: PrincipalTag,
               *, gate: Any = None, conditions: Iterable[str] = ()) -> Any:
        """A derived artifact (a summary, a ranking, a proposal's evidence, a prompt context). Every input is read THROUGH ``get`` as ``reader``: one the
        reader may not see makes the derivation refuse. The result is tagged as the reader's, not as the inputs' owners', and labelled (if a gate was
        given) as derived from every input's provider label, so ``check_learning`` / ``check_export`` still see HubSpot's restrictions."""
        got: Dict[Tuple[str, str], Any] = {}
        labels = []
        for kind, k in inputs:
            e = self._find(kind, k, reader)
            if e is None:
                raise PrincipalStoreError("a derived artifact needs every input to be readable by the person deriving it")
            got[(kind, k)] = e.value
            if e.label is not None:
                labels.append(e.label)
        out = value_fn(got)
        label = None
        g = gate or self._gate
        if g is not None and labels:
            label = g.derive(out, *labels, transform=transform)
        self.put(KIND_DERIVED, key, out, reader, label=label, inputs=inputs, conditions=conditions)
        return out

    # ── lifecycle ───────────────────────────────────────────────────────────────────────────────────────────
    def _sweep(self, now: float) -> None:
        for k in [k for k, e in self._d.items() if e.expires <= now]:
            del self._d[k]

    def purge(self, principal: str, connection_id: str = "") -> PurgeReport:
        """Delete every entry held for ``principal`` (and, when given, only that connection): cached records, context, derived artifacts, receipts.
        Entries DERIVED from a purged entry are purged too, wherever they are held (a summary of deleted data is not kept)."""
        with self._lock:
            doomed = {k for k, e in self._d.items() if e.tag.principal == principal and (not connection_id or e.tag.connection_id == connection_id)}
            changed = True
            while changed:                                         # a derivation from a purged entry goes with it, transitively
                changed = False
                purged_keys = {(self._d[k].kind, self._d[k].key) for k in doomed}
                for k, e in self._d.items():
                    if k not in doomed and any(i in purged_keys for i in e.inputs):
                        doomed.add(k)
                        changed = True
            removed: Dict[str, int] = {}
            for k in doomed:
                removed[self._d[k].kind] = removed.get(self._d[k].kind, 0) + 1
                del self._d[k]
            return PurgeReport(principal, connection_id, removed, self.count_for(principal, connection_id))

    def count_for(self, principal: str, connection_id: str = "") -> int:
        with self._lock:
            self._sweep(self._clock())
            return sum(1 for e in self._d.values() if e.tag.principal == principal and (not connection_id or e.tag.connection_id == connection_id))

    def holds_nothing_for(self, principal: str, connection_id: str = "") -> bool:
        return self.count_for(principal, connection_id) == 0


# ── receipts: ids and digests only, served per principal ────────────────────────────────────────────────────
def minimal_receipt(outcome: Any, identity: Dict[str, str]) -> Dict[str, Any]:
    """The part of a write outcome that may be kept: ids, the verdict, digests and who. ``outcome.minimised()`` already holds no field values; this adds
    the effective identity."""
    base = dict(outcome.minimised()) if hasattr(outcome, "minimised") else dict(outcome)
    base["identity"] = {k: identity.get(k, "") for k in ("principal", "agent", "tenant", "mode", "connection_id", "hubspot_user_id", "workload")}
    base["receipt_digest"] = _digest(base)
    return base
