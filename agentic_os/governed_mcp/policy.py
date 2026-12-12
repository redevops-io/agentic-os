"""Provider data-use policy for MCP tools: enforced before a call, carried on what comes back.

An MCP server is only a transport to a provider. Every governed MCP tool resolves to a declared PROVIDER and PROVIDER CAPABILITY, and that
pair has a data-use policy: which uses of its data are permitted. Anything not named is NOT permitted (default deny). This is the same
policy a native connector for the same provider and capability is held to, so going through MCP cannot widen it:

* a tool whose provider, capability or policy is unknown, or whose policy does not permit a requested use, is denied before anything is sent;
* the data a call returns carries a :class:`Provenance` tag (provider, capability, source, permitted uses, policy version) that a native
  connector's data carries in the same shape; data derived from tagged data inherits the INTERSECTION of the permitted uses
  (:meth:`Provenance.derive`), so an aggregate or an export cannot launder a restricted use;
* the policy comes from a :class:`PolicyResolver`: by default the shared provider data-use registry
  (``agentic_os.integrations.business.provider_data_use.yaml``) through ``registry_policy.RegistryPolicyResolver``; the operator's own
  declaration in the MCP file can only NARROW what the resolver permits, never widen it.

The use a call is made for is stated by the deployment (the embedder), never by the agent: a ``purpose`` argument would be the one thing
the caller could lie about.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Any, FrozenSet, Iterable, Mapping, Optional, Protocol, Tuple


class DataUse(str, enum.Enum):
    OPERATIONAL = "operational"                              # act on the data to do the task the user asked for
    INFERENCE = "inference"                                  # put the data in a model's context to answer
    PERSISTENT_COPY = "persistent_copy"                      # keep a copy beyond the task (retention, cache, index)
    EXTERNAL_MODEL_DISCLOSURE = "external_model_disclosure"  # send the data to a model provider / an external agent
    DERIVED_AGGREGATE = "derived_aggregate"                  # derive, aggregate or export new data from it
    RUNTIME_ADAPTIVE_LEARNING = "runtime_adaptive_learning"  # adapt the system's behaviour at run time from it
    MODEL_TRAINING = "model_training"                        # train or fine-tune a model on it
    CROSS_CUSTOMER_LEARNING = "cross_customer_learning"      # learn across customers from it
    AGENT_REGISTRATION_METERED = "agent_registration_metered"  # register an agent or meter usage against the provider
    # the six-purpose split (integrations/business/data_use_purposes.py); model_training above is the sixth
    OPERATIONAL_VERIFICATION = "operational_verification"    # check within the run that an operation did what it was asked to
    AUDIT_RETENTION = "audit_retention"                      # keep a record of what happened beyond the run
    QUALITY_EVALUATION = "quality_evaluation"                # collect outcomes in shadow and score them, no behaviour change
    OFFLINE_SELECTOR_RESEARCH = "offline_selector_research"  # compare selection policies offline on retained outcomes and metrics
    ADAPTIVE_POLICY_UPDATE = "adaptive_policy_update"        # change runtime behaviour (routing, selection) from outcomes


ALL_USES: FrozenSet[DataUse] = frozenset(DataUse)
#: what returning a tool's answer to an external agent amounts to: the agent is a model, outside the trust boundary
GATEWAY_RETURN_USES: FrozenSet[DataUse] = frozenset({DataUse.OPERATIONAL, DataUse.INFERENCE, DataUse.EXTERNAL_MODEL_DISCLOSURE})
DEFAULT_USES: FrozenSet[DataUse] = frozenset({DataUse.OPERATIONAL})


def parse_uses(raw: Iterable[Any], where: str = "uses") -> FrozenSet[DataUse]:
    out = set()
    for item in raw or ():
        try:
            out.add(DataUse(str(item)))
        except ValueError:
            raise ValueError(f"{where}: unknown data use {item!r}; one of {[u.value for u in DataUse]}") from None
    return frozenset(out)


@dataclass(frozen=True)
class ProviderPolicy:
    provider: str
    capability: str
    permitted: FrozenSet[DataUse] = frozenset()
    version: str = ""
    source: str = ""                                  # where the policy came from (the shared registry, the operator's file)
    detail: Tuple[Tuple[str, str], ...] = ()          # per use: "allow:<decision id>" or "deny:<code>" from the registry's engine (for receipts)

    def narrowed_by(self, declared: Optional[FrozenSet[DataUse]]) -> "ProviderPolicy":
        """The operator's declaration can only remove uses."""
        if declared is None:
            return self
        return ProviderPolicy(self.provider, self.capability, self.permitted & declared, self.version, self.source + "+operator", self.detail)


class PolicyResolver(Protocol):
    """The seam to the shared provider data-use registry (see ``registry_policy.RegistryPolicyResolver``). ``None`` = unknown: denied."""
    def resolve(self, provider: str, capability: str) -> Optional[ProviderPolicy]: ...


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str
    policy: Optional[ProviderPolicy] = None
    missing: Tuple[DataUse, ...] = ()


def decide(policy: Optional[ProviderPolicy], uses: Iterable[DataUse]) -> PolicyDecision:
    """Fail closed: no policy, or any requested use outside the permitted set, is a denial."""
    if policy is None:
        return PolicyDecision(False, "policy_unknown")
    wanted = frozenset(uses)
    if not wanted:
        return PolicyDecision(False, "no_use_stated", policy)
    missing = tuple(sorted(wanted - policy.permitted, key=lambda u: u.value))
    if missing:
        return PolicyDecision(False, "use_not_permitted", policy, missing)
    return PolicyDecision(True, "permitted", policy)


@dataclass(frozen=True)
class Provenance:
    """The tag on data that came through MCP. Its shape is the one a native connector's data carries: provider, capability, how it was obtained,
    which uses are permitted, and which policy said so."""
    provider: str
    capability: str
    source: str                                       # "mcp:<server>/<tool>"; a native connector says "connector:<name>"
    permitted_uses: FrozenSet[DataUse]
    policy_version: str = ""
    call_id: str = ""
    schema_hash: str = ""
    retrieved_at: float = 0.0
    derived_from: Tuple[str, ...] = ()
    label: Optional[Mapping[str, Any]] = None         # the shared registry's provenance label (``Label.to_dict()``): what a native connector's data carries

    def allows(self, *uses: DataUse) -> bool:
        return set(uses) <= self.permitted_uses

    def require(self, *uses: DataUse) -> None:
        missing = sorted(u.value for u in set(uses) - self.permitted_uses)
        if missing:
            raise PermissionError(f"policy_denied: {self.provider}/{self.capability} does not permit {missing}")

    @staticmethod
    def derive(*parts: "Provenance", capability: str = "derived", key: Optional[bytes] = None) -> "Provenance":
        """The tag for data computed from ``parts``: the intersection of what every input permits, so no derivation is freer than its inputs.
        ``key`` is the gate's seal key when labels are sealed with one (the shared engine refuses to merge a label it cannot verify)."""
        if not parts:
            raise ValueError("a derivation needs at least one tagged input")
        permitted = frozenset.intersection(*(p.permitted_uses for p in parts))
        labels = [p.label for p in parts if p.label]
        merged = None
        if labels:                                    # the shared scheme: every input's provider policy travels with the derived value
            from agentic_os.integrations.business.data_use import Label, merge_labels  # noqa: PLC0415
            merged = merge_labels([Label.from_dict(x) for x in labels], derived=True, transform=capability, key=key).to_dict()
        return Provenance(provider="+".join(sorted({p.provider for p in parts})), capability=capability, source="derived",
                          permitted_uses=permitted, policy_version=",".join(sorted({p.policy_version for p in parts if p.policy_version})),
                          derived_from=tuple(p.call_id or f"{p.provider}/{p.capability}" for p in parts), label=merged)

    def as_dict(self) -> dict:
        return {"provider": self.provider, "capability": self.capability, "source": self.source,
                "permitted_uses": sorted(u.value for u in self.permitted_uses), "policy_version": self.policy_version,
                "call_id": self.call_id, "schema_hash": self.schema_hash, "retrieved_at": self.retrieved_at,
                "derived_from": list(self.derived_from), "data_use": dict(self.label) if self.label else None}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Provenance":
        return cls(d["provider"], d["capability"], d["source"], parse_uses(d.get("permitted_uses", ())), d.get("policy_version", ""),
                   d.get("call_id", ""), d.get("schema_hash", ""), float(d.get("retrieved_at") or 0.0), tuple(d.get("derived_from", ())),
                   d.get("data_use") or None)
