"""Loads the provider data-use policy registry (``provider_data_use.yaml``) next to the connector capability registry.

The two files answer different questions about the same provider ids: ``connector_capabilities.yaml`` says what an adapter can do
(and which capabilities exist); ``provider_data_use.yaml`` says what the provider's terms let us do with the data. A capability that is
not in the connector registry (and not named in a policy ``capabilities:`` block) is unknown, and an unknown provider or capability
resolves to the all-UNKNOWN policy, which every gate denies. ``resolve_policy`` is the single call the MCP bridge, connectors and
exports should use to find the policy for a provider + capability.
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional, Set

from .capabilities import ConnectorCapabilityStatus, connector_capability, load_connector_capabilities
from .data_use import DataUseDecision, PolicyRegistry, ProviderPolicy, Tri


def default_policy_path() -> Path:
    return Path(__file__).resolve().parent / "provider_data_use.yaml"


def known_capabilities(capabilities_path: Optional[Path] = None) -> Dict[str, Set[str]]:
    """{provider: capability names} from the connector capability registry."""
    audit = load_connector_capabilities(capabilities_path)
    out: Dict[str, Set[str]] = {}
    for provider, node in (audit.get("providers") or {}).items():
        out[str(provider).lower()] = set((node or {}).get("capabilities") or {})
    for provider in audit.get("unsupported_priority_providers") or ():
        out.setdefault(str(provider).lower(), set())
    return out


def load_policy_registry(policy_path: Optional[Path] = None, *, capabilities_path: Optional[Path] = None) -> PolicyRegistry:
    import yaml  # noqa: PLC0415  (a base dependency; fail loudly if absent rather than returning an empty, permissive registry)
    doc = yaml.safe_load((policy_path or default_policy_path()).read_text()) or {}
    return PolicyRegistry.from_dict(doc, known_capabilities=known_capabilities(capabilities_path))


_CACHE: Dict[str, PolicyRegistry] = {}


def default_registry() -> PolicyRegistry:
    """The shipped registry, loaded once per process. Edit the YAML and restart; there is no runtime mutation path."""
    key = str(default_policy_path())
    if key not in _CACHE:
        _CACHE[key] = load_policy_registry()
    return _CACHE[key]


def resolve_policy(provider: str, capability: str, *, registry: Optional[PolicyRegistry] = None) -> ProviderPolicy:
    """The data-use policy for ``provider`` + ``capability``. Never raises; unknown provider or capability is all-UNKNOWN (deny)."""
    return (registry or default_registry()).resolve(provider, capability)


def effective_connector_status(provider: str, capability: str, *, registry: Optional[PolicyRegistry] = None,
                               capabilities_path: Optional[Path] = None) -> ConnectorCapabilityStatus:
    """The connector capability status after policy: a capability whose operational use is PROHIBITED (or whose provider/capability has no
    policy at all) is POLICY_BLOCKED even if an adapter exists; otherwise the connector registry's own status stands."""
    base = connector_capability(provider, capability, path=capabilities_path)
    pol = resolve_policy(provider, capability, registry=registry)
    if pol.known and pol.dim("operational_use").value is Tri.PROHIBITED and base.status is not ConnectorCapabilityStatus.UNSUPPORTED:
        return ConnectorCapabilityStatus.POLICY_BLOCKED
    return base.status


def explain(decision: DataUseDecision) -> str:
    """One line for a person: allowed or denied, why, and the clause."""
    head = "allowed" if decision.allowed else "denied"
    return f"{head} [{decision.code}] {decision.reason}" + (f" ({decision.clause_ref})" if decision.clause_ref else "")
