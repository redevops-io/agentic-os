"""Projects-API views for the Phase 9 cards (Deployment Inspection, Social Intelligence).

These compose the EXISTING builders (:func:`demo_inspection_mission`, :func:`social_mission_view`) into the
exact shapes the Projects UI renders (``DeploymentInspection`` / ``SocialMissionView`` in redevops-projects
``src/data/types.ts``). Nothing is re-derived here: severity, availability, approval and verification come
straight from the builders. The sample data is offline and says so in ``boundary`` / ``data_source``; a
live read happens only when an operator opts in with an explicit inspection target.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional

from ..social.discovery import to_opportunity
from ..social.fake_provider import replay_corpus
from .contracts import AgentCapabilities, CapabilityStatus
from .deployment_inspection import SENTINEL_READ_ENDPOINTS, _httpx_fetch, demo_inspection_mission
from .projections import social_mission_view

#: the demo's statement about its demonstration of a remediation, run through a stand-in adapter
_REMEDIATION_BOUNDARY = "simulated (governed fake adapter — the live SOC is never mutated)"
#: what a real installation says: it reads, and performs and demonstrates no remediation
READ_ONLY_BOUNDARY = "none: this app only reads the deployment"
#: how long one inspection may take in all. Its reads run one after another, and a screen that waits for it gives up after 15 seconds.
INSPECTION_LIMIT_S = 12.0

# Shaped like the real Edge Sentinel read endpoints (see tests/test_external_gateway_phase9.py).
SAMPLE_SNAPSHOT: Dict[str, dict] = {
    "/health": {"status": "ok", "core": "crowdsec", "connected": True},
    "/api/activity": {"connected": True, "has_threat": True,
                      "kpis": [{"label": "Threats blocked", "value": "5"}],
                      "decisions": [{"value": "45.143.200.14"}, {"value": "185.220.101.34"}]},
    "/api/backups/status": {"total": 5, "ok": 4, "never": ["listmonk (lifecycle)"],
                            "no_offsite": ["lago (billing)"], "unencrypted": []},
    "/api/network/review": {"peers": 4, "connected": 3, "risks": [
        {"kind": "broad_policy", "severity": "high", "detail": "policy Default allows All->All"},
        {"kind": "unapproved_peer", "severity": "high", "detail": "peer contractor-vm pending approval"},
        {"kind": "login_expired", "severity": "medium", "detail": "peer laptop-alex login expired"}]},
}


def deployment_inspection_view(target: str = "", *, project_id: str = "",
                               fetch: Optional[Callable[[str, str], Optional[dict]]] = None,
                               demonstrate_remediation: bool = True) -> dict:
    """``target`` set → read that deployment live (read-only GETs); empty → the offline sample snapshot.

    ``boundary.inspection`` says what the read established, and ``live`` only when a read succeeded: every read answered and the deployment reports its core
    connected. A target that was named but not reached is ``unreachable (<target> was not reached)`` and its result is not a result (no count, no
    findings, no action); a target that answered some reads, or answered that its core is not connected, is ``partial (...)`` with what was read.

    ``demonstrate_remediation`` (the explicit demo): a remediation of the top finding is run through a stand-in adapter and shown, labelled
    simulated. A real installation passes False: nothing is run, no approval, receipt or verification is shown, and the boundary says the app only
    reads. The whole inspection is bounded by ``INSPECTION_LIMIT_S``; a read that does not fit is a read that did not answer."""
    live = bool(target)
    boundary_remediation = _REMEDIATION_BOUNDARY if demonstrate_remediation else READ_ONLY_BOUNDARY
    base = fetch if fetch is not None else (None if live else (lambda _b, p: SAMPLE_SNAPSHOT.get(p)))
    answered: list = []
    deadline = time.monotonic() + INSPECTION_LIMIT_S
    if live:
        def use_fetch(b: str, p: str) -> Optional[dict]:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            got = base(b, p) if base is not None else _httpx_fetch(b, p, timeout=min(8.0, left))
            if got is not None:
                answered.append(p)
            return got
    else:
        use_fetch = base
    kwargs: Dict[str, Any] = {"fetch": use_fetch, "govern": demonstrate_remediation}
    if project_id:
        kwargs["project_id"] = project_id
    out = demo_inspection_mission(target or "sample://deployment", **kwargs)
    ins = out["inspection"]
    by_sev: Dict[str, list] = {}
    for f in ins["findings"]:
        by_sev.setdefault(f["severity"], []).append(f)
    view = {
        "mission": "Deployment Inspection",
        "target": ins["target"],
        "connected": ins["connected"],
        "boundary": {"inspection": "live" if live else "sample (offline fixture snapshot — no deployment was read)",
                     "remediation": boundary_remediation},
        "kpis": ins["kpis"],
        "findings": ins["findings"],
        "findings_by_severity": by_sev,
        "finding_count": len(ins["findings"]),
        # canned offers belong to the demonstration: nothing on a real installation performs them
        "proposed_actions": ins["proposed_actions"] if demonstrate_remediation else [],
        "sample_sources": ins.get("sample_sources", []),
        "governed_action": out["governed_action"],
    }
    if not live or (ins["connected"] and len(answered) == len(SENTINEL_READ_ENDPOINTS)):
        return view
    if not answered:
        reason = f"{target} was not reached"
        view.update(connected=False, kpis=[], findings=[], findings_by_severity={}, finding_count=None, proposed_actions=[], governed_action=None, sample_sources=[],
                    reason=reason, boundary={"inspection": f"unreachable ({reason})", "remediation": boundary_remediation})
        return view
    reason = (f"{len(answered)} of {len(SENTINEL_READ_ENDPOINTS)} reads answered" if len(answered) < len(SENTINEL_READ_ENDPOINTS)
              else "the deployment reports its security core is not connected")
    view.update(connected=False, reason=reason, boundary={"inspection": f"partial ({reason})", "remediation": boundary_remediation})
    return view


def social_intelligence_view() -> dict:
    """The Social Intelligence surface over the offline replay corpus (no live social provider enabled)."""
    corpus = replay_corpus()
    opps = [o for o in (to_opportunity(o, product_terms=["context", "rag"]) for o in corpus) if o]
    caps = {"reddit": AgentCapabilities(provider="reddit", statuses={
                "social.search_public": CapabilityStatus.POLICY_SCOPED}),
            "meta-muse": AgentCapabilities(provider="meta-muse", statuses={
                "social.search_public": CapabilityStatus.UNKNOWN})}
    view = social_mission_view(observations=len(corpus), opportunities=opps, market_signal_count=2,
                               provider_capabilities=caps,
                               sources=[("Reddit", "reddit", "social.search_public"),
                                        ("Meta/Muse", "meta-muse", "social.search_public")])
    view["data_source"] = "fixture corpus (no live social provider is enabled)"
    return view
