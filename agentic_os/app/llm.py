"""agentic_os.app.llm — the ONLY LLM client an app may import (plan §3.6, N7).

Every model call an app makes goes through here, so it goes through the ``GovernedModelRouter``:
the privacy mode (from ``REDEVOPS_PRIVACY_MODE``) gates whether anything may leave the trust
boundary, the route is chosen by data classification, an ``InferenceReceipt`` is produced for every
call, and there is no code path to ``api.anthropic.com`` / raw httpx. This is what makes
``REDEVOPS_PRIVACY_MODE`` real instead of a label.

Fail-closed on unclassified evidence: the kernel's ``DataClassification`` has no ``UNCLASSIFIED``
member and its lowest tier is ``PUBLIC`` — which would be the *most* permissive routing. So empty
classifications are treated here as ``unclassified_as`` (default ``CUSTOMER_CONFIDENTIAL``): a call
whose evidence was never classified is routed as if it were confidential, never as public (plan
§3.6 / §10.1). No compliant route -> ``RoutingRefused`` propagates (the router never silently falls
back to public inference).

The actual inference is a provider-specific ``Transport`` injected by the deployment; the kernel
ships the governance, not a vendor SDK. With no transport the client is route-only (decision +
receipt), which is what most governance tests and dry runs need.
"""
from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass
from typing import Any, Optional, Protocol, Tuple

from agentic_os.governance.classification import DataClassification
from agentic_os.governance.policy import PrivacyMode, privacy_mode_from_env
from agentic_os.governance.receipt import InferenceReceipt, receipt_for
from agentic_os.governance.routing import (
    GovernedModelRouter,
    ModelEndpoint,
    ModelRequest,
    RoutingRefused,
    TaskClass,
)

APP_LLM_CONTRACT_VERSION = "app-llm/v1"

# An app whose evidence was never classified is routed as if confidential — never public.
DEFAULT_UNCLASSIFIED_AS = DataClassification.CUSTOMER_CONFIDENTIAL


class Transport(Protocol):
    """The provider-specific inference call, injected by the deployment. It receives the ALREADY
    ROUTED, approved endpoint — it must never pick its own."""

    def generate(self, endpoint: ModelEndpoint, prompt: str, **kwargs: Any) -> str: ...


@dataclass(frozen=True)
class LLMResult:
    text: str
    endpoint: ModelEndpoint
    receipt: InferenceReceipt
    maximum_classification: DataClassification
    privacy_preserved: bool
    routing_reason: str


class GovernedLLM:
    """The governed LLM client. Construct from an explicit router, or :meth:`from_env` to pick the
    privacy mode up from the environment."""

    def __init__(self, router: GovernedModelRouter, *, transport: Optional[Transport] = None,
                 unclassified_as: DataClassification = DEFAULT_UNCLASSIFIED_AS) -> None:
        self._router = router
        self._transport = transport
        self._unclassified_as = unclassified_as

    @classmethod
    def from_env(cls, endpoints: Tuple[ModelEndpoint, ...] = (), *,
                 transport: Optional[Transport] = None,
                 unclassified_as: DataClassification = DEFAULT_UNCLASSIFIED_AS) -> "GovernedLLM":
        router = GovernedModelRouter(endpoints, mode=privacy_mode_from_env())
        return cls(router, transport=transport, unclassified_as=unclassified_as)

    @property
    def mode(self) -> PrivacyMode:
        return self._router.mode

    def _request(self, prompt: str, *, task_class: TaskClass,
                 classifications: Tuple[DataClassification, ...],
                 required_capabilities: Tuple[str, ...], tenant: str,
                 evidence_refs: Tuple[str, ...]) -> ModelRequest:
        effective = classifications or (self._unclassified_as,)   # fail closed on unclassified
        return ModelRequest(
            task=(prompt or "")[:120], task_class=task_class, classifications=tuple(effective),
            required_capabilities=tuple(required_capabilities), tenant=tenant,
            evidence_refs=tuple(evidence_refs),
        )

    def route_only(self, prompt: str, *, task_class: TaskClass = TaskClass.BUSINESS_REASONING,
                   classifications: Tuple[DataClassification, ...] = (),
                   required_capabilities: Tuple[str, ...] = (), tenant: str = "",
                   evidence_refs: Tuple[str, ...] = (),
                   tool_calls: Tuple[str, ...] = ()) -> LLMResult:
        """Resolve the route + receipt WITHOUT generating. Raises ``RoutingRefused`` (fail closed)
        when no compliant endpoint exists."""
        req = self._request(prompt, task_class=task_class, classifications=classifications,
                            required_capabilities=required_capabilities, tenant=tenant,
                            evidence_refs=evidence_refs)
        decision = self._router.route(req)
        if not decision.permitted or decision.endpoint is None:
            # mirror require_route's fail-closed contract
            self._router.require_route(req)  # raises RoutingRefused
        endpoint = decision.endpoint
        receipt = receipt_for(endpoint, maximum_classification=req.max_classification,
                              evidence_refs=req.evidence_refs, tool_calls=tool_calls)
        return LLMResult(text="", endpoint=endpoint, receipt=receipt,
                         maximum_classification=req.max_classification,
                         privacy_preserved=decision.privacy_preserved, routing_reason=decision.reason)

    def complete(self, prompt: str, *, task_class: TaskClass = TaskClass.BUSINESS_REASONING,
                 classifications: Tuple[DataClassification, ...] = (),
                 required_capabilities: Tuple[str, ...] = (), tenant: str = "",
                 evidence_refs: Tuple[str, ...] = (), tool_calls: Tuple[str, ...] = (),
                 **transport_kwargs: Any) -> LLMResult:
        """Route (fail-closed) then generate via the injected transport. With no transport this is
        route-only and ``text`` is empty."""
        routed = self.route_only(prompt, task_class=task_class, classifications=classifications,
                                 required_capabilities=required_capabilities, tenant=tenant,
                                 evidence_refs=evidence_refs, tool_calls=tool_calls)
        text = ""
        if self._transport is not None:
            text = self._transport.generate(routed.endpoint, prompt, **transport_kwargs)
        return LLMResult(text=text, endpoint=routed.endpoint, receipt=routed.receipt,
                         maximum_classification=routed.maximum_classification,
                         privacy_preserved=routed.privacy_preserved,
                         routing_reason=routed.routing_reason)


def _is_in_boundary_host(base: str, hosts: "Tuple[str, ...] | None" = None) -> bool:
    """Whether ``base`` is actually INSIDE the trust boundary — a CHECKED property, not the operator's word.
    True only for loopback, a private/LAN/link-local address, an internal-suffix name (``.local``,
    ``.internal``, ``.svc``, ``.cluster.local``), or a host explicitly allowlisted in
    ``REDEVOPS_LLM_IN_BOUNDARY_HOSTS`` (comma-separated). A public host (``api.openai.com``, …) is NOT
    in-boundary no matter what ``REDEVOPS_LLM_BASE_URL`` is set to, so the receipt can never claim it is."""
    import os
    import ipaddress
    from urllib.parse import urlparse
    host = (urlparse(base).hostname or "").lower()
    if not host:
        return False
    if hosts is None:
        from agentic_os.app.llm_settings import in_boundary_hosts
        hosts = in_boundary_hosts()             # never through the installation's endpoint store, which asks this while reading itself
    allow = set(hosts)
    if host in allow:
        return True
    if host == "localhost" or host.endswith((".local", ".internal", ".svc", ".cluster.local")):
        return True
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False   # a public DNS name is not trusted as in-boundary unless explicitly allowlisted
    return _is_private_network_ip(ip)


#: The address ranges that are this computer's or a private network's. Python's ``ip.is_private`` is NOT used: it also says True for the
#: documentation ranges (TEST-NET-1/2/3, 2001:db8::/32), 0.0.0.0/8, the benchmarking range 198.18.0.0/15, the reserved 240.0.0.0/4 and the
#: broadcast address, none of which is a network the person owns, so an endpoint there would be labelled "inside" (audit TF-11).
_PRIVATE_V4 = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8"))
_PRIVATE_V6 = tuple(ipaddress.ip_network(n) for n in ("::1/128", "fe80::/10", "fc00::/7"))


def _is_private_network_ip(ip: "ipaddress.IPv4Address | ipaddress.IPv6Address") -> bool:
    """Loopback, RFC 1918, link-local, unique-local (fc00::/7), and the IPv4-mapped forms of these. Everything else is outside."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    nets = _PRIVATE_V4 if isinstance(ip, ipaddress.IPv4Address) else _PRIVATE_V6
    return any(ip in n for n in nets)


def _installation_ceiling(st: Any) -> "DataClassification | None":
    """The most sensitive classification the endpoint may receive, or None (no ceiling: a hosted deployment as before).

    For settings from the installation's own store: the highest of the categories the person allowed it (agentic_os/model_egress.py). For a
    separately started service: ``REDEVOPS_LLM_MAX_CLASSIFICATION``, which the desktop writes into model.env (review N-2); a value that is
    not a data class allows only public data."""
    if getattr(st, "source", "") != "installation":
        given = (getattr(st, "max_classification", "") or "").strip().lower()
        if not given:
            return None
        try:
            return DataClassification(given)
        except ValueError:
            return DataClassification.PUBLIC
    from agentic_os.model_egress import CLASSIFICATION
    cats = [CLASSIFICATION[c] for c in getattr(st, "categories", ()) if c in CLASSIFICATION]
    return max(cats, key=lambda d: d.rank) if cats else DataClassification.PUBLIC


def default_in_boundary_endpoint(st: Any = None) -> "ModelEndpoint | None":
    """The app's self-hosted in-boundary model, from ``REDEVOPS_LLM_BASE_URL`` — or ``None`` when unset OR
    when the configured host is NOT actually inside the boundary. Labelling an endpoint IN_BOUNDARY means
    anything it receives (up to SECRET) stays inside the boundary, so that label must be verified, not taken
    from config: if ``REDEVOPS_LLM_BASE_URL`` points at a public host, this returns ``None`` (fail-closed —
    no in-boundary model) rather than mint an endpoint whose receipt would falsely claim in-boundary. An
    operator whose in-boundary model has a public DNS name allowlists it via ``REDEVOPS_LLM_IN_BOUNDARY_HOSTS``."""
    import os
    from agentic_os.governance.routing import ExecutionBoundary
    from agentic_os.app.llm_settings import load_llm_settings
    st = load_llm_settings() if st is None else st
    base = st.base_url
    if not base or not _is_in_boundary_host(base, st.in_boundary_hosts):
        return None
    # the installation's own endpoint receives only what the person allowed it (their categories' ceiling), never SECRET by default
    ceiling = _installation_ceiling(st)
    return ModelEndpoint(model_id=st.model,
                         provider="self-hosted", boundary=ExecutionBoundary.IN_BOUNDARY,
                         accepts=DataClassification.SECRET if ceiling is None else ceiling, network_route=base)


def consented_external_endpoint(st: Any = None) -> "ModelEndpoint | None":
    """The configured endpoint OUTSIDE the trust boundary that the person explicitly allowed for their apps' records, or None.

    Consent is never inferred from configuration: it is the person's authorization of that endpoint for ``app_state`` in the installation's
    store (agentic_os/model_egress.py), carried to a separately started service as ``REDEVOPS_LLM_ALLOW_EXTERNAL`` naming exactly the
    configured base address (agentic_os/llm_env.py). An operator's explicit ``REDEVOPS_PRIVACY_MODE=strict_private`` still refuses it. The
    endpoint accepts up to CUSTOMER_CONFIDENTIAL (the classification of the apps' records), never SECRET."""
    import os
    from agentic_os.app.llm_settings import load_llm_settings
    from agentic_os.governance.routing import ExecutionBoundary
    from agentic_os.model_egress import normalize_base
    st = load_llm_settings() if st is None else st
    base = st.base_url
    if not base or not st.allow_external or _is_in_boundary_host(base, st.in_boundary_hosts):
        return None
    if normalize_base(st.allow_external) != normalize_base(base):
        return None
    if (os.environ.get("REDEVOPS_PRIVACY_MODE", "") or "").strip().lower() == PrivacyMode.STRICT_PRIVATE.value:
        return None
    ceiling = _installation_ceiling(st)
    accepts = DataClassification.CUSTOMER_CONFIDENTIAL
    if ceiling is not None and ceiling.rank < accepts.rank:
        accepts = ceiling
    return ModelEndpoint(model_id=st.model, provider="person-authorized", boundary=ExecutionBoundary.EXTERNAL,
                         accepts=accepts, network_route=base, external_data_processor=True)


def governed_text(prompt: str, *, classifications: Tuple[DataClassification, ...] = (),
                  task_class: TaskClass = TaskClass.BUSINESS_REASONING,
                  max_tokens: int = 900, temperature: float = 0.5, system: str = "") -> "str | None":
    """One-call governed inference for an app (the N7 replacement for an ad-hoc ``_llm_*`` helper that
    posted to api.anthropic.com on its own): route the prompt through the GovernedLLM to the configured
    in-boundary model and return the text, or ``None`` if no compliant route exists — fail-closed, so the
    app degrades and NEVER silently falls back to an external provider.

    Business/customer evidence is ``CUSTOMER_CONFIDENTIAL`` by default, so in strict-private mode it can
    only reach the in-boundary endpoint; an external route is refused.
    """
    from agentic_os.app.transports import OpenAICompatibleTransport
    from agentic_os.app.llm_settings import LLMKeyUnavailable, load_llm_settings
    st = load_llm_settings()                                  # read ONCE: the endpoint, its route and its key all come from the same settings
    if getattr(st, "problem", ""):
        # the person chose a model for their apps that cannot be used now: no model call, and never another endpoint in its place (N-1)
        logging.getLogger(__name__).warning("model call not made: %s", st.problem)
        return None
    ep = default_in_boundary_endpoint(st)
    consented = None
    if ep is None:
        consented = consented_external_endpoint(st)          # only the outside endpoint the person explicitly allowed for their apps
        if consented is None:
            return None
    try:
        transport = OpenAICompatibleTransport.from_settings(st)
    except LLMKeyUnavailable as e:
        logging.getLogger(__name__).warning("model call not made: %s", e)         # the configured key cannot be read: degrade, send nothing
        return None
    if st.source == "installation":
        transport = _AuditedTransport(transport, st, system + prompt)   # every send to the person's endpoint: audited BEFORE it leaves (N-6)
    if consented is not None:
        # the person's explicit authorization of this outside endpoint for their apps' records IS the deliberate choice "open" mode names,
        # for this endpoint only (the same rule as agentic_os/model_egress.py); its ceiling stays CUSTOMER_CONFIDENTIAL
        gov = GovernedLLM(GovernedModelRouter((consented,), mode=PrivacyMode.OPEN), transport=transport)
    else:
        gov = GovernedLLM.from_env(endpoints=(ep,), transport=transport)
    try:
        # routed first (fail closed): the installation's endpoint is refused, before anything is sent, data above what the person allowed it
        res = gov.complete(prompt, task_class=task_class,
                           classifications=classifications or (DEFAULT_UNCLASSIFIED_AS,),
                           system=system, max_tokens=max_tokens, temperature=temperature)
    except RoutingRefused:
        return None       # no compliant endpoint: nothing was sent
    except Exception:
        return None       # transport error (or the audit could not be written, so nothing was sent) → degrade, don't leak
    txt = (res.text or "").strip()
    return txt or None


class _AuditedTransport:
    """The transport of a governed app's call to the installation's endpoint: the ``send`` line (sizes and a digest, never the content) is
    written to the model-egress audit before the request leaves, and the outcome after it. When the audit cannot be written, nothing is
    sent (the call fails and the app degrades)."""

    def __init__(self, inner: Any, st: Any, payload: str):
        self._inner, self._st, self._payload = inner, st, payload

    def generate(self, endpoint: ModelEndpoint, prompt: str, **kwargs: Any) -> str:
        from agentic_os.installation_config import audit_outcome, audit_send
        st = self._st
        boundary = "outside" if st.allow_external else "inside"
        audit_send(endpoint_id=getattr(st, "endpoint_id", ""), boundary=boundary, categories=tuple(getattr(st, "categories", ())),
                   prompt=self._payload, source="governed_app")          # raises: no audit line, no send
        try:
            text = self._inner.generate(endpoint, prompt, **kwargs)
        except Exception:
            _outcome(audit_outcome, st, ok=False)
            raise
        _outcome(audit_outcome, st, ok=bool((text or "").strip()))
        return text


def _outcome(audit_outcome: Any, st: Any, *, ok: bool) -> None:
    try:
        audit_outcome(endpoint_id=getattr(st, "endpoint_id", ""), source="governed_app", ok=ok)
    except Exception:                                         # noqa: BLE001 - logged: the send itself is already in the audit
        logging.getLogger(__name__).warning("the outcome of a governed app's send could not be written to the model-egress audit")


__all__ = [
    "APP_LLM_CONTRACT_VERSION",
    "DEFAULT_UNCLASSIFIED_AS",
    "Transport",
    "LLMResult",
    "GovernedLLM",
    "consented_external_endpoint",
    "default_in_boundary_endpoint",
    "governed_text",
]
