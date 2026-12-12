"""Enforcement points for provider data-use policy (PUBLIC, deterministic, no model in the path).

:class:`DataUseGate` owns the registry, an optional seal key and a receipt sink, and gives each place where data leaves or persists
one call that returns a :class:`~.data_use.DataUseDecision` (and records its receipt):

    tag / tag_mcp / derive / local / synthetic     labels travel with data (derived data inherits every input's restrictions)
    check_invoke                                    before calling a provider (agent registration, metering)
    check_model_egress                              before provider data is sent to a model (external model = disclosure + inference)
    check_persist                                   before persistence beyond a declared retention class
    check_learning                                  before provider-derived data enters a learning store, dataset or pool
    check_purpose                                   one of the six purposes (data_use_purposes.py): operational verification, audit
                                                    retention, quality evaluation, offline selector research, adaptive policy update,
                                                    model training; each is the conjunction of its engine questions and its
                                                    provider-terms answers, and never weaker than check_learning
    check_export / export                           at export; the exported envelope carries the label, and a write into another
                                                    connector's system records lineage so reading it back is not a clean slate

Nothing here relaxes a label. A bare value (no label) is untagged and, unless the gate was told otherwise, denied.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from agentic_os._platform.files import append_line as _append_line, fsync_enabled

from .data_use import (
    DataUseDecision, DataUseRequest, Label, LabelError, PolicyRegistry, Purpose, Tagged, decide, derive as _derive,
    label_for, local_label, merge_labels, synthetic_label)
from .data_use_purposes import DataPurpose, PurposeDecision, PurposeTerms, default_terms, evaluate as _evaluate_purpose
from .data_use_registry import default_registry


class DataUseDenied(PermissionError):
    """Raised by ``require`` / ``export`` when a use is denied. ``decision`` carries the reason, the clause and the receipt."""

    def __init__(self, decision: DataUseDecision):
        super().__init__(f"[{decision.code}] {decision.reason}")
        self.decision = decision


class LineageStore:
    """Remembers which provider labels went into which object in another connector's system, so a later read of that object by the
    other connector is tagged with the original restrictions as well (a round trip through a system of record is not a clean slate).
    In memory; pass ``path`` to also append one JSON line per record (labels hold policy snapshots and ids, never content)."""

    def __init__(self, path: Optional[str] = None):
        self._by: Dict[str, List[Label]] = {}
        self._path = Path(path) if path else None
        self._lock = threading.Lock()

    @staticmethod
    def _key(provider: str, object_ref: str) -> str:
        return f"{str(provider).strip().lower()}\x00{object_ref}"

    def record(self, provider: str, object_ref: str, label: Label) -> None:
        if not (provider and object_ref):
            return
        k = self._key(provider, object_ref)
        with self._lock:
            self._by.setdefault(k, []).append(label)
            if self._path is not None:
                _append_line(self._path, json.dumps({"provider": provider, "object_ref": object_ref, "label": label.to_dict()}, sort_keys=True),
                             fsync=fsync_enabled())

    def lookup(self, provider: str, object_ref: str) -> Tuple[Label, ...]:
        with self._lock:
            return tuple(self._by.get(self._key(provider, object_ref), ()))


Sink = Callable[[dict], None]


class DataUseGate:
    def __init__(self, registry: Optional[PolicyRegistry] = None, *, seal_key: Optional[bytes] = None, sink: Optional[Sink] = None,
                 lineage: Optional[LineageStore] = None, untagged: str = "deny", tenant: Optional[str] = None,
                 purpose_terms: Optional[PurposeTerms] = None):
        if untagged not in ("deny", "allow"):
            raise ValueError("untagged must be 'deny' or 'allow'")
        self.registry = registry or default_registry()
        self._key = seal_key
        self._sink = sink
        self.lineage = lineage
        self.untagged = untagged
        self.tenant = tenant
        self._purpose_terms = purpose_terms
        self.receipts: List[dict] = []

    # ── labels ──────────────────────────────────────────────────────────────────────────────────────────
    def tag(self, provider: str, capability: str, value: Any, *, tenant: Optional[str] = None, ref: str = "",
            object_ref: str = "", channel: str = "direct", via: Iterable[str] = ()) -> Tagged:
        """Label what a connector returned. An unknown provider or capability is labelled with the all-UNKNOWN policy (so every
        gate denies it); it is never left unlabelled. ``object_ref`` lets previously exported lineage for that object carry over."""
        pol = self.registry.resolve(provider, capability)
        hops = tuple(via) + ((f"channel:{channel}",) if channel != "direct" else ())
        label = label_for(pol, tenant=tenant or self.tenant, ref=ref or object_ref, via=hops, key=self._key)
        if self.lineage and object_ref:
            prior = self.lineage.lookup(pol.provider, object_ref)
            if prior:
                try:
                    label = merge_labels([label, *prior], derived=True, transform="lineage", key=self._key)
                except LabelError:                       # a lineage record that fails its seal: keep it, unverifiable, so every gate denies
                    label = replace(label, seal="invalid-lineage")
        return Tagged(value, label)

    def tag_run(self, run: Any, *, tenant: Optional[str] = None) -> Tuple[Tagged, ...]:
        """Label every step payload of a governed MissionRun (``agentic_os.integrations.execution.MissionRun``) at the one place provider
        data enters the Integration Plane: each step's data carries its provider + capability policy and its provider object id."""
        return tuple(self.tag(str(getattr(st, "provider", "")), str(getattr(st, "capability", "")), dict(getattr(st, "data", {}) or {}),
                              tenant=tenant, ref=str(getattr(st, "provider_object_id", "") or ""))
                     for st in getattr(run, "steps", ()))

    def tag_mcp(self, server: str, provider: str, capability: str, value: Any, **kw: Any) -> Tagged:
        """Label data that arrived through an MCP server: same policy as the provider's own connector, plus the hop it took."""
        return self.tag(provider, capability, value, channel="mcp", via=(f"mcp:{server}",), **kw)

    def derive(self, value: Any, *inputs: Any, transform: str) -> Tagged:
        return _derive(value, *inputs, transform=transform, key=self._key)

    def local(self, value: Any) -> Tagged:
        return Tagged(value, local_label(self._key))

    def synthetic(self, value: Any, *, generator: str) -> Tagged:
        return Tagged(value, synthetic_label(generator, key=self._key))

    def _label_of(self, subject: Any) -> Optional[Label]:
        if isinstance(subject, Tagged):
            return subject.label
        if isinstance(subject, Label):
            return subject
        if isinstance(subject, (list, tuple, set, frozenset)) or hasattr(subject, "__next__"):
            items = list(subject)
            tagged = [x.label if isinstance(x, Tagged) else x for x in items if isinstance(x, (Tagged, Label))]
            if not tagged or (len(tagged) != len(items) and self.untagged != "allow"):
                return None
            bad = next((lb for lb in tagged if not lb.verify(self._key)), None)
            return bad if bad is not None else merge_labels(tagged, key=self._key)
        return None

    # ── decisions ───────────────────────────────────────────────────────────────────────────────────────
    def _run(self, req: DataUseRequest) -> DataUseDecision:
        d = decide(req, registry=self.registry, seal_key=self._key)
        r = d.receipt()
        self.receipts.append(r)
        if self._sink is not None:
            self._sink(r)
        return d

    def _req(self, purpose: Purpose, subject: Any, point: str, **kw: Any) -> DataUseRequest:
        kw.setdefault("tenant", self.tenant)
        kw["conditions"] = frozenset(kw.get("conditions") or ())
        return DataUseRequest(purpose=purpose, label=self._label_of(subject), point=point, untagged=self.untagged, **kw)

    def check_invoke(self, provider: str, capability: str, *, channel: str = "direct", conditions: Iterable[str] = (),
                     point: str = "provider-invoke") -> DataUseDecision:
        """Before calling a provider: is the (provider, capability) known, is the agent registered where required, is metering acknowledged."""
        pol = self.registry.resolve(provider, capability)
        return self._run(DataUseRequest(Purpose.INVOKE, label_for(pol, key=self._key), point=point, channel=channel,
                                        conditions=frozenset(conditions), tenant=self.tenant))

    def check_model_egress(self, subject: Any, *, destination_kind: str, destination_id: str = "", conditions: Iterable[str] = (),
                           retention_class: str = "transient", point: str = "model-egress") -> DataUseDecision:
        return self._run(self._req(Purpose.MODEL_INFERENCE, subject, point, destination_kind=destination_kind,
                                   destination_id=destination_id, conditions=conditions, retention_class=retention_class))

    def check_persist(self, subject: Any, *, retention_class: str, store_id: str = "", conditions: Iterable[str] = (),
                      point: str = "persist") -> DataUseDecision:
        return self._run(self._req(Purpose.RETAIN, subject, point, destination_id=store_id, conditions=conditions,
                                   retention_class=retention_class))

    def check_learning(self, subject: Any, *, kind: str, store_id: str = "", scope: str = "single_customer",
                       retention_class: str = "persistent", conditions: Iterable[str] = (), point: str = "learning") -> DataUseDecision:
        """``kind``: 'adaptive' (runtime-level, no weight change), 'training' (weights), or 'pooling' (across customers)."""
        purpose = {"adaptive": Purpose.ADAPTIVE_LEARNING, "training": Purpose.TRAINING, "pooling": Purpose.CROSS_CUSTOMER_POOL}.get(kind)
        if purpose is None:
            raise ValueError("kind must be 'adaptive', 'training' or 'pooling'")
        return self._run(self._req(purpose, subject, point, destination_kind="dataset", destination_id=store_id, scope=scope,
                                   retention_class=retention_class, conditions=conditions, produces_derived=True))

    @property
    def purpose_terms(self) -> PurposeTerms:
        if self._purpose_terms is None:
            self._purpose_terms = default_terms()
        return self._purpose_terms

    def check_purpose(self, subject: Any, purpose: Any, *, retention_class: Optional[str] = None, scope: str = "single_customer",
                      store_id: str = "", conditions: Iterable[str] = (), channel: str = "direct",
                      point: str = "") -> PurposeDecision:
        """One of the six purposes (:class:`~.data_use_purposes.DataPurpose`). Every engine question the purpose maps to is asked and
        its receipt recorded, then the purpose receipt (which nests them) is recorded. Denied unless every question is allowed."""
        p = DataPurpose(purpose.value if isinstance(purpose, DataPurpose) else str(purpose))
        d = _evaluate_purpose(p, self._label_of(subject), registry=self.registry, terms=self.purpose_terms,
                              point=point or f"purpose:{p.value}", retention_class=retention_class, scope=scope, tenant=self.tenant,
                              conditions=conditions, destination_id=store_id, channel=channel, untagged=self.untagged,
                              seal_key=self._key)
        r = d.receipt()
        self.receipts.append(r)
        if self._sink is not None:
            self._sink(r)
        return d

    def check_telemetry(self, subject: Any, *, point: str = "telemetry", conditions: Iterable[str] = ()) -> DataUseDecision:
        """Content-free operational metrics about a use of provider data (counts, latency, cost). Content is not telemetry."""
        return self._run(self._req(Purpose.TELEMETRY, subject, point, data_form="content_free", conditions=conditions))

    def check_export(self, subject: Any, *, destination_kind: str, destination_id: str = "", conditions: Iterable[str] = (),
                     channel: str = "direct", retention_class: str = "transient", scope: str = "single_customer",
                     point: str = "export") -> DataUseDecision:
        return self._run(self._req(Purpose.EXPORT, subject, point, destination_kind=destination_kind, destination_id=destination_id,
                                   conditions=conditions, channel=channel, retention_class=retention_class, scope=scope))

    @staticmethod
    def require(decision: DataUseDecision) -> DataUseDecision:
        if not decision.allowed:
            raise DataUseDenied(decision)
        return decision

    def export(self, subject: Any, *, destination_kind: str, destination_id: str = "", conditions: Iterable[str] = (),
               object_ref: str = "", point: str = "export") -> dict:
        """Check, then return the envelope to hand over: ``{"data", "_data_use"}``. The label travels with the data, so the receiving
        connector or MCP server can be held to it; a write into a customer system also records lineage for ``object_ref``."""
        if not isinstance(subject, Tagged):
            self.require(self.check_export(subject, destination_kind=destination_kind, destination_id=destination_id,
                                          conditions=conditions, point=point))
            raise LabelError("export needs a Tagged value (the label is part of what is exported)")
        d = self.require(self.check_export(subject, destination_kind=destination_kind, destination_id=destination_id,
                                           conditions=conditions, point=point))
        if self.lineage and object_ref and destination_kind == "customer_system" and subject.label.leaves:
            self.lineage.record(destination_id, object_ref, subject.label)
        env = subject.to_envelope()
        env["_data_use_receipt"] = d.decision_id
        return env

    def import_envelope(self, env: Mapping[str, Any]) -> Tagged:
        """Receive an exported envelope. A missing, edited or forged label raises: the data is not accepted as untagged."""
        return Tagged.from_envelope(env, key=self._key)


@dataclass(frozen=True)
class DataUseCheck:
    """Provider-labelled data about to be sent somewhere, plus the gate that judges it: handed to a seam that does not know providers
    (``ModelEgress.decide(..., data_use=DataUseCheck(gate, subject))``) so it can ask before choosing to send."""
    gate: "DataUseGate"
    subject: Any
    conditions: Tuple[str, ...] = ()

    def check_model_egress(self, destination_kind: str, destination_id: str = "") -> DataUseDecision:
        return self.gate.check_model_egress(self.subject, destination_kind=destination_kind, destination_id=destination_id,
                                            conditions=self.conditions, point="sidekick-model-egress")


# ── agent gateway: the export gate for what an external agent receives ──────────────────────────────────────
class DataUseEgressPolicy:
    """An ``agent_gateway.gateway.EgressPolicy`` that adds the provider data-use check in front of an inner policy.

    A capability handler that returns provider data should return a :class:`Tagged`. A ``Tagged`` output is checked as an export to a
    third party (the external agent is outside the trust boundary); if allowed, the bare value goes on to the inner policy (redaction
    etc.). A bare output from a capability whose manifest names a provider in the policy registry is treated as a stripped tag and
    withheld. Output from capabilities that name no registered provider (internal apps) passes to the inner policy unchanged: this is
    a stated limit, see docs/PROVIDER_DATA_USE_POLICY.md."""

    def __init__(self, gate: DataUseGate, inner: Any = None, *, conditions: Iterable[str] = ()):
        if inner is None:
            from agentic_os.agent_gateway.gateway import _AllowAllEgress  # noqa: PLC0415
            inner = _AllowAllEgress()
        self.gate, self.inner, self.conditions = gate, inner, tuple(conditions)

    def decide(self, output: Any, data_classes: Tuple[Any, ...], principal: Any, manifest: Any):
        from agentic_os.agent_gateway.contracts import EgressAction  # noqa: PLC0415
        point = f"agent-gateway:{getattr(manifest, 'name', '')}"
        dest = str(getattr(principal, "client_id", "") or "agent")
        if isinstance(output, Tagged):
            d = self.gate.check_export(output, destination_kind="third_party_system", destination_id=dest,
                                       conditions=self.conditions, point=point)
            if not d.allowed:
                return EgressAction.DENY, None, (f"data-use:{d.code}",)
            action, out, rules = self.inner.decide(output.value, data_classes, principal, manifest)
            return action, out, (f"data-use:{d.code}",) + tuple(rules)
        provider = str(getattr(manifest, "provider", "") or "")
        if provider and self.gate.registry.has_provider(provider):
            d = self.gate.check_export(output, destination_kind="third_party_system", destination_id=dest,
                                       conditions=self.conditions, point=point)
            return EgressAction.DENY, None, (f"data-use:{d.code}",)
        return self.inner.decide(output, data_classes, principal, manifest)
