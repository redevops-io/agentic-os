"""The adapter between the MCP bridge and the shared provider data-use registry (``integrations/business/provider_data_use.yaml``).

The registry's engine (``data_use.decide``) is the only place a data-use decision is made. This module never re-implements it: it asks the
engine one question per :class:`~.policy.DataUse` for a (provider, capability) and reports the set of uses the engine would allow
right now. The bridge then intersects that set with what the operator declared (narrow only) and with what the call needs.

* unknown provider, unknown capability, an UNKNOWN or PROHIBITED dimension, an unmet condition, an unregistered agent where the provider
  requires registration, unacknowledged metering: the engine denies, so the use is not in the set (fail closed);
* ``conditions`` are facts the DEPLOYMENT attests (for example ``customer_authorised_connection``); the agent never supplies them;
* each result carries the shared provenance label (``gate.tag_mcp``), so MCP data is held to the same restrictions as the provider's
  native connector data, and an export of it is judged by the same engine.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional, Tuple

from agentic_os.integrations.business.data_use import (
    DataUseRequest, Label, LabelError, Purpose, Tagged, decide as engine_decide, label_for, merge_labels)
from agentic_os.integrations.business.data_use_gate import DataUseEgressPolicy, DataUseGate
from agentic_os.integrations.business.data_use_purposes import DataPurpose, evaluate as purpose_evaluate

from .policy import DataUse, ProviderPolicy

#: how each use is put to the engine. Inference and disclosure are asked as one question (an external model): the answer does not say
#: whether the model is outside the boundary, so the stricter reading is taken.
_ASK = {
    DataUse.OPERATIONAL: dict(purpose=Purpose.RETAIN, retention_class="transient"),
    DataUse.INFERENCE: dict(purpose=Purpose.MODEL_INFERENCE, destination_kind="external_model"),
    DataUse.EXTERNAL_MODEL_DISCLOSURE: dict(purpose=Purpose.MODEL_INFERENCE, destination_kind="external_model"),
    DataUse.PERSISTENT_COPY: dict(purpose=Purpose.RETAIN, retention_class="persistent"),
    DataUse.DERIVED_AGGREGATE: dict(purpose=Purpose.RETAIN, retention_class="transient", produces_derived=True, derived=True),
    DataUse.RUNTIME_ADAPTIVE_LEARNING: dict(purpose=Purpose.ADAPTIVE_LEARNING, retention_class="persistent", produces_derived=True),
    DataUse.MODEL_TRAINING: dict(purpose=Purpose.TRAINING, retention_class="persistent", produces_derived=True),
    DataUse.CROSS_CUSTOMER_LEARNING: dict(purpose=Purpose.CROSS_CUSTOMER_POOL, retention_class="persistent", scope="cross_customer",
                                          produces_derived=True),
    DataUse.AGENT_REGISTRATION_METERED: dict(purpose=Purpose.INVOKE),
}

#: uses judged by the six-purpose layer (each is its engine questions AND its provider-terms answers). The two older learning uses are
#: ALSO held to their purpose, so they can only get stricter: runtime adaptive learning needs adaptive_policy_update, training needs
#: model_training (which itself includes the engine's adaptive-learning question).
_PURPOSE = {
    DataUse.OPERATIONAL_VERIFICATION: DataPurpose.OPERATIONAL_VERIFICATION,
    DataUse.AUDIT_RETENTION: DataPurpose.AUDIT_RETENTION,
    DataUse.QUALITY_EVALUATION: DataPurpose.QUALITY_EVALUATION,
    DataUse.OFFLINE_SELECTOR_RESEARCH: DataPurpose.OFFLINE_SELECTOR_RESEARCH,
    DataUse.ADAPTIVE_POLICY_UPDATE: DataPurpose.ADAPTIVE_POLICY_UPDATE,
    DataUse.RUNTIME_ADAPTIVE_LEARNING: DataPurpose.ADAPTIVE_POLICY_UPDATE,
    DataUse.MODEL_TRAINING: DataPurpose.MODEL_TRAINING,
}


class RegistryPolicyResolver:
    """``PolicyResolver`` over the shared registry held by a :class:`DataUseGate`. ``resolve`` never raises and never returns a permissive
    policy for something the registry does not know: it returns ``None`` (the bridge denies)."""

    def __init__(self, gate: Optional[DataUseGate] = None, *, conditions: Iterable[str] = (), channel: str = "mcp") -> None:
        self.gate = gate or DataUseGate()
        self.conditions = frozenset(conditions)
        self.channel = channel

    def resolve(self, provider: str, capability: str) -> Optional[ProviderPolicy]:
        shared = self.gate.registry.resolve(provider, capability)
        if not shared.known:
            return None
        base = label_for(shared, via=(f"channel:{self.channel}",))
        permitted, detail = set(), []
        for use, ask in _ASK.items():
            ask = dict(ask)
            derived = ask.pop("derived", False)
            label = merge_labels([base], derived=True, transform="mcp-policy-probe") if derived else base
            req = DataUseRequest(label=label, point=f"governed-mcp:{use.value}", conditions=self.conditions, channel=self.channel, **ask)
            d = engine_decide(req, registry=self.gate.registry)
            detail.append((use.value, ("allow:" if d.allowed else "deny:") + (d.decision_id if d.allowed else d.code)))
            if d.allowed:
                permitted.add(use)
        for use, purpose in _PURPOSE.items():
            pd = purpose_evaluate(purpose, base, registry=self.gate.registry, terms=self.gate.purpose_terms,
                                  point=f"governed-mcp:{use.value}", conditions=self.conditions, channel=self.channel)
            detail.append((f"{use.value}:purpose", ("allow:" if pd.allowed else "deny:") + (pd.decision_id if pd.allowed else pd.code)))
            if use in _ASK:
                if not pd.allowed:
                    permitted.discard(use)
            elif pd.allowed:
                permitted.add(use)
        # a call cannot be made at all unless the provider can be invoked (agent registration, metering): operational use depends on it too
        if DataUse.AGENT_REGISTRATION_METERED not in permitted:
            permitted.discard(DataUse.OPERATIONAL)
            permitted.discard(DataUse.OPERATIONAL_VERIFICATION)
        return ProviderPolicy(shared.provider, shared.capability, frozenset(permitted), shared.digest[:16], "registry", tuple(detail))

    def tag(self, server: str, provider: str, capability: str, value: Any, *, call_id: str = "", tenant: Optional[str] = None) -> Tagged:
        """The label a native connector would put on this data, plus the hop it took (the MCP server)."""
        return self.gate.tag_mcp(server, provider, capability, value, tenant=tenant, ref=call_id)


def label_dict(tagged: Tagged) -> dict:
    return tagged.label.to_dict()


class McpTaggedEgress:
    """An agent-gateway ``EgressPolicy`` for gateways that serve governed MCP capabilities. The bridge's output is a plain dict (it must stay
    serialisable for the audit and idempotency stores) that carries the shared label under ``provenance.data_use``. This wrapper rebuilds
    the :class:`Tagged` from that label, verifies it, and hands it to :class:`DataUseEgressPolicy`, so the same export check a native
    connector's data meets applies. A dict whose label is missing or fails verification is passed on untagged, which that policy withholds
    when the capability names a registered provider."""

    def __init__(self, gate: DataUseGate, inner: Any = None, *, conditions: Iterable[str] = ()) -> None:
        self._egress = DataUseEgressPolicy(gate, inner, conditions=conditions)
        self._gate = gate

    def decide(self, output: Any, data_classes: Tuple[Any, ...], principal: Any, manifest: Any):
        label = None
        if isinstance(output, Mapping):
            raw = (output.get("provenance") or {}).get("data_use") if isinstance(output.get("provenance"), Mapping) else None
            if raw:
                try:
                    cand = Label.from_dict(raw)
                    if cand.verify(getattr(self._gate, "_key", None)):
                        label = cand
                except (LabelError, KeyError, TypeError, ValueError):
                    label = None
        return self._egress.decide(Tagged(output, label) if label is not None else output, data_classes, principal, manifest)
