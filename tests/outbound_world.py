"""A complete outbound world for tests: stores, guard, boundary, gateway, simulator. FIXTURE-TESTED: the provider is ``integration.sim`` (SQLite), no network.

Not a test module (no ``test_`` prefix); imported by ``test_outbound_*``.
"""
from __future__ import annotations

import os
import signal
import threading
from dataclasses import replace
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

from agentic_os.agent_gateway import outbound_capabilities
from agentic_os.agent_gateway.contracts import GatewayPrincipal, GatewayRequest, GatewayStatus
from agentic_os.agent_gateway.gateway import AgentGateway, InMemoryAuditSink
from agentic_os.agent_gateway.registry import CapabilityRegistry
from agentic_os.integration.adapters import SimAdapter
from agentic_os.integration.bindings import BindingStore
from agentic_os.integration import calendar_sim
from agentic_os.integration.calendar_adapters import ADAPTER_CLASSES as CALENDAR_ADAPTERS, CalendarLocks
from agentic_os.integration.consent_store import ConsentStore
from agentic_os.integration.outbound import BoundaryGuard, OutboundApprovals, OutboundBoundary, TicketMint, effect_id_for
from agentic_os.integration.outbox import EffectOutbox
from agentic_os.integration.provider_policy_table import PolicyEnforcer, QuotaLedger, load_provider_policies
from agentic_os.integration.sim import SimBackend
from agentic_os.integration.standing_authorization import QuietHours, StandingAuthorizer, StandingPolicy, StandingStore, StaticDirectory, registry_operation
from agentic_os.mission.authority import AuthorityGuard, SqliteEnvelopeStore, SqliteLedger
from agentic_os.overlays import Principal
from runtime_contracts.integration import ConnectivityBinding, ConnectivityMode, Environment, HolderKind

T = "acme"
EXPIRY = "2027-03-01T00:00:00Z"
LEADS = [f"lead{n}@example.invalid" for n in range(80)]


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:          # 2027-01-15T08:00:00Z
        self.t = t

    def __call__(self) -> float:
        return self.t


class DictSecrets:
    def __init__(self, d: Optional[Dict[str, str]] = None) -> None:
        self.d = dict(d or {})

    def get(self, ref: str) -> Optional[str]:
        return self.d.get(ref)


def binding(bid: str = "b-mail", provider: str = "gmail", mode: ConnectivityMode = ConnectivityMode.DIRECT, **kw: Any) -> ConnectivityBinding:
    base = dict(binding_id=bid, tenant=T, provider=provider, mode=mode, credential_ref=f"ref/{bid}", environment=Environment.SANDBOX,
                holder_kind=HolderKind.MANAGED_SERVICE if mode is ConnectivityMode.MANAGED else HolderKind.CUSTOMER, holder_id="holder-1")
    base.update(kw)
    return ConnectivityBinding(**base)


GRANTS: Dict[str, Iterable[str]] = {}


def authorize(principal: Principal, perm: str) -> bool:
    return perm in GRANTS.get(principal.id, ())


def gp(subject: str, tenant: str = T) -> GatewayPrincipal:
    return GatewayPrincipal(Principal(subject, "service", (), tenant), client_id="test-client", workspace=tenant)


class World:
    """Everything one tenant needs, rooted in ``root`` so a second process can open the same files (``World.open(root)``)."""

    def __init__(self, root: Any, clock: Optional[Callable[[], float]] = None, *, hooks: Optional[Callable[[str, str], None]] = None, dedup: bool = False,
                 fresh: bool = True) -> None:
        self.root = str(root)
        self.clock = clock or Clock()
        p = lambda n: os.path.join(self.root, n)            # noqa: E731
        self.consent = ConsentStore(p("consent.db"), clock=self.clock)
        self.bindings = BindingStore(p("bindings.db"), clock=self.clock)
        self.quota = QuotaLedger(p("quota.db"))
        self.policies = PolicyEnforcer(load_provider_policies(), self.quota, clock=self.clock)
        self.authority = AuthorityGuard(SqliteEnvelopeStore(p("authority.db")), SqliteLedger(p("authority.db.usage")), clock=self.clock)
        self.store = StandingStore(p("standing.db"), clock=self.clock)
        self.directory = StaticDirectory({"existing_customers": LEADS, "inbound_leads": LEADS})
        self.standing = StandingAuthorizer(self.store, self.authority, self.bindings, directory=self.directory, clock=self.clock)
        self.approvals = OutboundApprovals(p("outbound.db"), clock=self.clock)
        self.guard = BoundaryGuard(approvals=self.approvals, bindings=self.bindings, policies=self.policies, consent=self.consent, clock=self.clock, standing=self.standing)
        self.outbox = EffectOutbox(p("outbox.db"), clock=self.clock, require_guard=True, hooks=hooks)
        self.backend = SimBackend(p("sim.db"))
        self.mint = TicketMint()
        self.secrets = DictSecrets({"ref/b-mail": "sim-key-mail", "ref/b-crm": "sim-key-crm", "ref/b-chat": "sim-key-chat", "ref/b-pub": "sim-key-pub", "ref/b-bill": "sim-key-bill",
                                    "ref/b-cal": "sim-key-cal", "ref/b-msal": "sim-key-msal"})
        self.cal = calendar_sim.CalendarSim(p("cal.db"), clock=self.clock)                  # the calendar provider simulator (Google and Graph shapes over one SQLite file)
        self.cal_locks = CalendarLocks(p("cal_locks.db"), clock=self.clock)
        if fresh:
            for key in ("sim-key-cal", "sim-key-msal"):
                self.cal.add_credential(key, key)
            self.bindings.put(binding("b-cal", "google_calendar"), actor="owner")
            self.bindings.put(binding("b-msal", "microsoft_graph_calendar", ConnectivityMode.SELF_HOSTED, holder_kind=HolderKind.OPERATOR), actor="owner")
            for key in ("sim-key-mail", "sim-key-crm", "sim-key-chat", "sim-key-pub", "sim-key-bill"):
                self.backend.add_credential(key, key)
            self.bindings.put(binding("b-mail", "gmail"), actor="owner")
            self.bindings.put(binding("b-crm", "twenty", ConnectivityMode.SELF_HOSTED, holder_kind=HolderKind.OPERATOR), actor="owner")
            self.bindings.put(binding("b-chat", "whatsapp_business"), actor="owner")
            self.bindings.put(binding("b-pub", "postiz", ConnectivityMode.SELF_HOSTED, holder_kind=HolderKind.OPERATOR), actor="owner")
            self.bindings.put(binding("b-bill", "lago", ConnectivityMode.SELF_HOSTED, holder_kind=HolderKind.OPERATOR), actor="owner")
        self.dedup = dedup
        self.adapters = {pr: self._factory(pr) for pr in ("gmail", "twenty", "whatsapp_business", "postiz", "lago")}
        self.adapters.update({pr: self._cal_factory(pr) for pr in CALENDAR_ADAPTERS})
        self.boundary = OutboundBoundary(guard=self.guard, outbox=self.outbox, approvals=self.approvals, mint=self.mint, adapters=self.adapters,
                                         secrets=self.secrets, clock=self.clock)
        self.registry = CapabilityRegistry()
        outbound_capabilities.register(self.registry, self.boundary)
        self.audit = InMemoryAuditSink()
        self.gateway = AgentGateway(registry=self.registry, authorize=authorize, audit=self.audit, **outbound_capabilities.gateway_kwargs(self.boundary))
        GRANTS["agent:a1"] = {"comms.send", "crm.write", "social.publish", "billing.refund", "calendar.write", "calendar.read"}
        GRANTS["agent:ro"] = set()
        self.n = 0

    def _factory(self, provider: str) -> Callable[[Any, str], SimAdapter]:
        return lambda b, cred: SimAdapter(self.mint, self.backend, provider=provider, credential=cred, dedup=self.dedup)

    def _cal_factory(self, provider: str) -> Callable[[Any, str], Any]:
        return lambda b, cred: CALENDAR_ADAPTERS[provider](self.mint, provider=provider, base_url="http://calendar.invalid", credential=cred,
                                                           transport=calendar_sim.transport(self.cal), locks=self.cal_locks)

    # ── data ─────────────────────────────────────────────────────────────────────────────────────────
    def lead(self, purpose: str = "service", channel: str = "email", binding_id: str = "b-mail") -> str:
        self.n += 1
        who = LEADS[self.n]
        self.consent.grant(T, who, channel, purpose, source="web_form", evidence_ref=f"form-{self.n}", captured_via=binding_id)
        return who

    def policy(self, pid: str = "p1", **kw: Any) -> StandingPolicy:
        b = self.bindings.get(T, kw.pop("binding_id", "b-mail"))
        base = dict(policy_id=pid, channel="email", recipient_selector="inbound_leads", message_classes=("acknowledgement", "missing_info_request"),
                    operations=("email.message.send",), max_calls=20, spend_limit_minor=0, currency="USD", expires_at=EXPIRY, granted_by="owner")
        base.update(kw)
        return StandingPolicy.for_binding(b, **base)

    def standing_policy(self, pid: str = "p1", **kw: Any) -> StandingPolicy:
        p = self.policy(pid, **kw)
        self.standing.register(p, actor="owner")
        return p

    def args(self, key: str, *, subject: Optional[str] = None, body: str = "Thanks for your enquiry. Could you send the delivery postcode?", **kw: Any) -> Dict[str, Any]:
        a = dict(binding_id="b-mail", subject=subject or self.lead(), channel="email", purpose="service", message_class="missing_info_request", body=body,
                 idempotency_key=key)
        a.update(kw)
        return a

    def request(self, capability: str, args: Mapping[str, Any], *, protocol: str = "rest", subject: str = "agent:a1") -> GatewayRequest:
        return GatewayRequest(gp(subject), capability, dict(args), idempotency_key=args.get("idempotency_key"), protocol=protocol)

    def call(self, capability: str, args: Mapping[str, Any], **kw: Any) -> Any:
        return self.gateway.invoke(self.request(capability, args, **kw))

    def send(self, args: Mapping[str, Any], **kw: Any) -> Any:
        return self.call("comms.send", args, **kw)

    def eid(self, args: Mapping[str, Any]) -> str:
        return effect_id_for(T, str(args["binding_id"]), str(args["idempotency_key"]))

    def approve(self, args: Mapping[str, Any], by: str = "person:owner") -> dict:
        return self.boundary.approve(T, self.eid(args), approver=by)

    def receipt(self, args: Mapping[str, Any]) -> dict:
        return self.boundary.receipt(T, self.eid(args))

    def state(self, result: Any, args: Mapping[str, Any]) -> str:
        """The effect's state as a caller learns it: from the result when it carries the receipt, else from the receipt the boundary keeps."""
        if getattr(result, "output", None):
            return result.output["state"]
        return self.receipt(args)["state"]

    def row(self, args: Mapping[str, Any]) -> Optional[dict]:
        return self.outbox.get(self.eid(args))


def die_at(point: str) -> Callable[[str, str], None]:
    """A hook that kills THIS process with SIGKILL at ``point`` (a real crash: no cleanup, no ``finally``)."""
    def hook(p: str, effect_id: str) -> None:
        if p == point:
            os.kill(os.getpid(), signal.SIGKILL)
    return hook


def crm_grant(w: "World", grant_id: str = "g-crm", binding_id: str = "b-crm", **kw: Any) -> str:
    """A terms grant for the CRM record writes of one connection (the older terms-only mechanism: record writes have no recipient to select)."""
    from runtime_contracts.integration import StandingGrantTerms
    b = w.bindings.get(T, binding_id)
    base = dict(grant_id=grant_id, tenant=T, binding_id=binding_id, binding_fingerprint=b.authority_fingerprint(),
                operations=("crm.person.upsert", "crm.opportunity.create", "crm.opportunity.update_stage"), spend_limit_minor=0, currency="USD",
                expires_at=EXPIRY, granted_by="owner", max_calls=50)
    base.update(kw)
    w.bindings.grant(StandingGrantTerms(**base), actor="owner")
    return grant_id


def chat_args(w: "World", key: str, *, cost: int = 25, subject: Optional[str] = None, **kw: Any) -> Dict[str, Any]:
    """A WhatsApp-shaped message inside the 24 h window, with a declared price (the policy table carries none on purpose)."""
    who = subject or w.lead("service", "whatsapp", "b-chat")
    a = dict(binding_id="b-chat", subject=who, channel="whatsapp", purpose="service", message_class="missing_info_request", body="Which postcode should we use?",
             idempotency_key=key, cost_minor=cost, last_inbound_at=w.clock.t - 120)
    a.update(kw)
    return a


def chat_policy(w: "World", pid: str = "pc", **kw: Any) -> StandingPolicy:
    base = dict(channel="whatsapp", operations=("chat.message.send",), binding_id="b-chat", max_calls=50, spend_limit_minor=100, currency="USD")
    base.update(kw)
    return w.standing_policy(pid, **base)
