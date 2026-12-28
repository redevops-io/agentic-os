"""The business-connector capability registry (plan §5).

A machine-readable providers × capabilities registry with an explicit status vocabulary, so the platform
never claims an integration merely because an API exists. This is the business-SaaS counterpart to the
external-agent capability audit (``agent_gateway/external/external_agent_capabilities.yaml``); it stays in
the Integration Plane by the extend-Integration-Plane decision, separate from the external-agent gateway.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple


# ── the qualification taxonomy: five INDEPENDENT facts per capability (see connector_capabilities.yaml) ──────────────────────
# None of them implies another. `status` (below) is only the contract tier; these say what a real account showed and what may be used.
LIVE_VERIFICATION_STATES = ("NOT_VERIFIED", "VERIFIED")             # a real provider account exercised it: evidence file + date + scope of the claim
MINIMUM_SCOPE_STATES = ("NOT_QUALIFIED", "QUALIFIED")               # the least-privilege scope set was established by a reduced-scope credential
OAUTH_STATES = ("NOT_QUALIFIED", "QUALIFIED")                       # the hosted OAuth path (consent, refresh, granted scopes) exercised the capability
COMMERCIAL_STATES = ("UNKNOWN", "ELIGIBLE", "BLOCKED")              # the provider's terms permit this use commercially (never inferred from access)
AVAILABILITY_STATES = ("DEFAULT", "OPT_IN", "DISABLED")             # wired by default / only when a caller opts in / never


class ConnectorCapabilityStatus(str, enum.Enum):
    VERIFIED = "VERIFIED"                      # contract-verified (fixtures/conformance); see `verification`
    AVAILABLE_UNVERIFIED = "AVAILABLE_UNVERIFIED"
    UNKNOWN = "UNKNOWN"
    UNSUPPORTED = "UNSUPPORTED"
    POLICY_BLOCKED = "POLICY_BLOCKED"

    @property
    def usable(self) -> bool:
        """Only VERIFIED capabilities may be wired into a Mission by default; everything else is treated
        as unavailable (fail-closed). AVAILABLE_UNVERIFIED is opt-in with caution, decided upstream."""
        return self is ConnectorCapabilityStatus.VERIFIED


@dataclass(frozen=True)
class ConnectorCapability:
    provider: str
    capability: str
    status: ConnectorCapabilityStatus
    tier: int = 0
    write: bool = False
    auth: str = ""
    verification: str = ""                    # "contract" | "" : the contract tier only; says nothing about a real account
    human_required: bool = False
    #: --- the qualification taxonomy (independent fields; see the module header) ---
    live_verification: str = "NOT_VERIFIED"   # NOT_VERIFIED | VERIFIED; VERIFIED needs live_evidence (a file in the repo), live_date and live_scope
    live_evidence: str = ""
    live_date: str = ""
    live_scope: str = ""                      # what the live run does and does not show (one account, which credential, ...)
    minimum_scope: str = "NOT_QUALIFIED"      # NOT_QUALIFIED | QUALIFIED; QUALIFIED needs a non-empty minimum_scopes and the evidence file
    minimum_scopes: Tuple[str, ...] = ()
    oauth_qualification: str = "NOT_QUALIFIED"
    commercial_eligibility: str = "UNKNOWN"   # UNKNOWN | ELIGIBLE | BLOCKED; ELIGIBLE/BLOCKED need commercial_basis. Access is never evidence.
    commercial_basis: str = ""
    availability: str = "DISABLED"            # DEFAULT | OPT_IN | DISABLED (derived from `status` when a row does not say)
    unverified: str = ""                      # AVAILABLE_UNVERIFIED rows: the API facts that could not be confirmed

    @property
    def live(self) -> bool:
        """Read-only compatibility view of ``live_verification`` (the old HubSpot boolean)."""
        return self.live_verification == "VERIFIED"

    @property
    def usable(self) -> bool:
        """Wired by default: contract-verified, availability DEFAULT, and not commercially BLOCKED."""
        return (self.status is ConnectorCapabilityStatus.VERIFIED and self.availability == "DEFAULT"
                and self.commercial_eligibility != "BLOCKED")

    def permitted(self, *, opted_in: bool = False) -> bool:
        """May a caller use it? DEFAULT: yes. OPT_IN: only when the caller opted in. DISABLED, a commercially BLOCKED capability, and any
        status other than VERIFIED / AVAILABLE_UNVERIFIED (UNKNOWN, UNSUPPORTED, POLICY_BLOCKED): never, opt-in or not."""
        if self.status not in (ConnectorCapabilityStatus.VERIFIED, ConnectorCapabilityStatus.AVAILABLE_UNVERIFIED):
            return False
        if self.availability == "DISABLED" or self.commercial_eligibility == "BLOCKED":
            return False
        return self.availability == "DEFAULT" or bool(opted_in)

    def why_not_permitted(self) -> str:
        if self.status not in (ConnectorCapabilityStatus.VERIFIED, ConnectorCapabilityStatus.AVAILABLE_UNVERIFIED):
            return f"status is {self.status.value}"
        if self.commercial_eligibility == "BLOCKED":
            return "commercial eligibility is BLOCKED"
        if self.availability == "DISABLED":
            return "availability is DISABLED"
        return f"availability is {self.availability} (opt in with allow_unverified)"


def _default_path() -> Path:
    return Path(__file__).resolve().parent / "connector_capabilities.yaml"


def load_connector_capabilities(path: Optional[Path] = None) -> dict:
    text = (path or _default_path()).read_text()
    try:
        import yaml  # noqa: PLC0415
        return yaml.safe_load(text) or {}
    except Exception:
        # PyYAML should be present (it is a base dep); if not, fail loud rather than silently empty.
        raise


def _state(spec: Mapping[str, Any], key: str, allowed: Tuple[str, ...], default: str) -> Tuple[str, Mapping[str, Any]]:
    """One taxonomy field in either accepted form: a bare state (``NOT_VERIFIED``) or a mapping (``{state: VERIFIED, evidence: ...}``)."""
    raw = spec.get(key)
    detail: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    state = str((detail.get("state") if detail else raw) or default)
    if state not in allowed:
        raise ValueError(f"{key}: {state!r} is not one of {allowed}")
    return state, detail


def _row(provider: str, auth: str, cap: str, spec: Mapping[str, Any], defaults: Mapping[str, Any]) -> ConnectorCapability:
    """One registry row. A provider's ``defaults`` supply any taxonomy field the row does not state; the row wins."""
    merged = {**{k: v for k, v in defaults.items() if k not in spec}, **spec}
    status = ConnectorCapabilityStatus(str(merged.get("status", "UNKNOWN")))
    if "live" in merged:
        raise ValueError(f"{provider}.{cap}: the legacy `live:` marker is retired; use live_verification (see connector_capabilities.yaml)")
    lv, lv_d = _state(merged, "live_verification", LIVE_VERIFICATION_STATES, "NOT_VERIFIED")
    ms, ms_d = _state(merged, "minimum_scope_qualification", MINIMUM_SCOPE_STATES, "NOT_QUALIFIED")
    oa, _ = _state(merged, "oauth_qualification", OAUTH_STATES, "NOT_QUALIFIED")
    ce, ce_d = _state(merged, "commercial_eligibility", COMMERCIAL_STATES, "UNKNOWN")
    derived = ("DEFAULT" if status is ConnectorCapabilityStatus.VERIFIED else
               "OPT_IN" if status is ConnectorCapabilityStatus.AVAILABLE_UNVERIFIED else "DISABLED")
    av = str(merged.get("availability") or derived)
    if av not in AVAILABILITY_STATES:
        raise ValueError(f"availability: {av!r} is not one of {AVAILABILITY_STATES}")
    return ConnectorCapability(
        provider=provider, capability=cap, status=status, tier=int(merged.get("tier", 0)), write=bool(merged.get("write", False)), auth=auth,
        verification=str(merged.get("verification", "")), human_required=bool(merged.get("human_required", False)),
        live_verification=lv, live_evidence=str(lv_d.get("evidence", "")), live_date=str(lv_d.get("date", "")), live_scope=str(lv_d.get("scope", "")),
        minimum_scope=ms, minimum_scopes=tuple(str(x) for x in (ms_d.get("scopes") or ())),
        oauth_qualification=oa, commercial_eligibility=ce, commercial_basis=str(ce_d.get("basis", "")),
        availability=av, unverified=str(merged.get("unverified", "")))


def provider_capabilities(provider: str, *, path: Optional[Path] = None) -> Tuple[ConnectorCapability, ...]:
    audit = load_connector_capabilities(path)
    node = (audit.get("providers", {}) or {}).get(provider)
    if not node:
        return ()
    auth = str(node.get("auth", ""))
    defaults = node.get("defaults") or {}
    return tuple(_row(provider, auth, cap, spec or {}, defaults) for cap, spec in (node.get("capabilities", {}) or {}).items())


def connector_capability(provider: str, capability: str, *,
                         path: Optional[Path] = None) -> ConnectorCapability:
    """Look up one capability. A provider/capability not in the registry is UNKNOWN (fail-closed) —
    unless the provider is listed as an unsupported priority provider, in which case UNSUPPORTED."""
    for c in provider_capabilities(provider, path=path):
        if c.capability == capability:
            return c
    audit = load_connector_capabilities(path)
    known_absent = ((audit.get("unsupported_capabilities") or {}).get(provider) or {}).get(capability)
    if isinstance(known_absent, dict):       # a capability the provider is KNOWN not to offer (or its terms forbid): say so, fail closed
        try:
            st = ConnectorCapabilityStatus(str(known_absent.get("status", "UNSUPPORTED")))
        except ValueError:
            st = ConnectorCapabilityStatus.UNSUPPORTED
        return ConnectorCapability(provider=provider, capability=capability, status=st)
    if provider in (audit.get("unsupported_priority_providers", []) or []):
        st = ConnectorCapabilityStatus.UNSUPPORTED
    else:
        st = ConnectorCapabilityStatus.UNKNOWN
    return ConnectorCapability(provider=provider, capability=capability, status=st)
