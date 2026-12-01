"""W1 as a running service of the installed app: the stores, the boundary, the gateway and the worker built from one directory, the approval source that
puts the follow-up cards on the app's Approvals screen, a projection into an installed application, and the person's routes.

Opt-in: ``AGENTIC_OS_W1_DIR`` names a directory that holds ``w1.json`` (see ``W1Config.load``). Nothing is mounted without it.

* Webhooks are NOT mounted here. The installed app's capability gate admits only the person's own session (that is its security property), so a
  provider's signed POST cannot reach it. ``w1_receiver`` serves the real webhook route in its own process over the same inbox file; this service
  reads that inbox. (A hosted deployment mounts ``webhook_route.install_from_env`` as before.)
* The secrets in ``w1.json`` are a file-backed stand-in for a credential broker, for the local profile and the demonstration only.
* The provider endpoints are those the configuration names; the demonstration points them at the simulators (``integration.sim``), and an item that
  only ran against them is fixture-tested.
"""
# No ``from __future__ import annotations``: FastAPI resolves the route handlers' annotations (Request, Body) from the enclosing scope.
import json
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from agentic_os.agent_gateway import outbound_capabilities
from agentic_os.agent_gateway.contracts import GatewayPrincipal
from agentic_os.agent_gateway.gateway import AgentGateway, InMemoryAuditSink
from agentic_os.agent_gateway.registry import CapabilityRegistry
from agentic_os.mission.authority import AuthorityGuard, SqliteEnvelopeStore, SqliteLedger
from agentic_os.overlays import Principal
from runtime_contracts.integration import ConnectivityBinding, ConnectivityMode, Environment, HolderKind

from . import context_keys
from .adapters import HttpAdapter
from .approval_card import mask_subject
from .bindings import BindingStore
from .consent_store import ConsentStore
from .durable_inbox import DurableEventInbox
from .identity_graph import SqliteIdentityStore
from .outbound import BoundaryGuard, OutboundApprovals, OutboundBoundary, TicketMint, effect_from_json
from .outbox import EffectOutbox
from .provider_policy_table import PolicyEnforcer, QuotaLedger, load_provider_policies
from .standing_authorization import StandingAuthorizer, StandingPolicy, StandingStore
from .w1 import FollowupQueue, GatewayCaller, LeadDirectory, LeadWorker, SidekickFollowup, W1Config, W1Store, context_resolver

ENV_DIR = "AGENTIC_OS_W1_DIR"
SOURCE = "outbound"                                    # the approval-center source id of this service's cards
APP_ID = "lead-pipeline"
SERVICE_SUBJECTS = ("worker:w1", "scheduler:w1", "mission:w1")
PERMISSIONS = ("comms.send", "crm.write")


class FileSecrets:
    """``ref -> secret`` from a JSON file of the local profile (mode 0600). Not a credential broker."""

    def __init__(self, path: str) -> None:
        self.path = path

    def get(self, ref: str) -> Optional[str]:
        try:
            return json.load(open(self.path)).get(ref)
        except (OSError, ValueError):
            return None

    def put(self, ref: str, value: str) -> None:
        """Store a credential (write-only from the person's screen). Atomic: written beside the file, mode 0600, then renamed over it."""
        try:
            cur = json.load(open(self.path))
        except (OSError, ValueError):
            cur = {}
        cur[ref] = value
        tmp = f"{self.path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(cur, f)
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)


def _binding(d: Mapping[str, Any], tenant: str) -> ConnectivityBinding:
    return ConnectivityBinding(binding_id=d["id"], tenant=tenant, provider=d["provider"], mode=ConnectivityMode(d["mode"]), credential_ref=d["credential_ref"],
                               holder_kind=HolderKind(d.get("holder_kind", "customer")), holder_id=d.get("holder_id", "owner"),
                               environment=Environment(d.get("environment", "sandbox")), base_url=d.get("base_url", ""), cost_model_ref=d.get("cost_model_ref", ""))


APP_DEFINITION = {
    "schema": "aos.app-definition/v1", "id": APP_ID, "name": "Lead pipeline", "version": 1,
    "summary": "Leads that reached you through a signed form or ad, with what was done for each: written to your CRM, qualified by your criteria, followed up.",
    "capabilities": [],
    "state": {"collections": [{"name": "leads", "max_records": 500, "fields": [
        {"name": "name", "type": "text", "required": True}, {"name": "email", "type": "text"}, {"name": "stage", "type": "text"},
        {"name": "qualification", "type": "text"}, {"name": "crm_person", "type": "text"}, {"name": "crm_opportunity", "type": "text"},
        {"name": "follow_up", "type": "text"}, {"name": "last_receipt", "type": "text"}]}]},
    "views": [{"id": "main", "title": "Leads", "blocks": [{"type": "records", "collection": "leads", "columns": ["name", "stage", "qualification", "follow_up"]}]}],
}


class W1Service:
    def __init__(self, root: str, cfg: Mapping[str, Any], *, app_store: Any = None, context_store: Any = None, clock: Callable[[], float] = time.time) -> None:
        self.root, self.cfg, self.clock, self.app_store = root, dict(cfg), clock, app_store
        self.tenant = str(cfg.get("tenant", "local"))
        p = lambda n: os.path.join(root, n)                       # noqa: E731
        self.consent = ConsentStore(p("consent.db"), clock=clock)
        self.bindings = BindingStore(p("bindings.db"), clock=clock)
        self.quota = QuotaLedger(p("quota.db"))
        self.policies = PolicyEnforcer(load_provider_policies(), self.quota, clock=clock)
        self.authority = AuthorityGuard(SqliteEnvelopeStore(p("authority.db")), SqliteLedger(p("authority.db.usage")), clock=clock)
        self.store = StandingStore(p("standing.db"), clock=clock)
        self.w1 = W1Store(p("w1.db"), clock=clock)
        self.standing = StandingAuthorizer(self.store, self.authority, self.bindings, directory=LeadDirectory(self.w1), clock=clock)
        self.approvals = OutboundApprovals(p("outbound.db"), clock=clock, ttl_s=float(cfg.get("approval_ttl_s", 3600)))
        self.guard = BoundaryGuard(approvals=self.approvals, bindings=self.bindings, policies=self.policies, consent=self.consent, clock=clock, standing=self.standing)
        self.outbox = EffectOutbox(p("outbox.db"), clock=clock, require_guard=True)
        self.mint = TicketMint()
        for b in cfg.get("bindings", []):
            if self.bindings.get(self.tenant, b["id"]) is None:
                self.bindings.put(_binding(b, self.tenant), actor="setup")
        for role, bid in (cfg.get("routes") or {}).items():
            if not self.w1.route(self.tenant, role):
                self.w1.set_route(self.tenant, role, bid, actor="setup")
        self.secrets = FileSecrets(p("secrets.json"))
        from .provider_status import ProviderStatusService   # noqa: PLC0415
        self.status = ProviderStatusService(p("integration_status.db"), self.bindings, self.secrets, standing=self.standing, clock=clock)
        self.idempotency_path = p("ui_idempotency.db")
        base = {b["provider"]: b.get("base_url", "") for b in cfg.get("bindings", [])}
        self.adapters = {prov: self._adapter(prov) for prov in {b["provider"] for b in cfg.get("bindings", [])}}
        self.boundary = OutboundBoundary(guard=self.guard, outbox=self.outbox, approvals=self.approvals, mint=self.mint, adapters=self.adapters, secrets=self.secrets, clock=clock)
        self.extensions: List[Any] = []                  # workflows built over this service's boundary (W3): they add roles, timelines, descriptors, permissions
        self.permissions, self.service_subjects = set(PERMISSIONS), set(SERVICE_SUBJECTS)
        self.registry = CapabilityRegistry()
        # The gateway of an installed app runs in the production profile, which refuses a gateway without durable authority: every service subject
        # (the worker, the scheduler, a mission, Sidekick) holds a stored, expiring envelope. The envelope bounds WHO may ask; it never stands in for
        # the approval of an effect, which is the boundary's (so the capabilities are registered MANDATORY at this gateway).
        from agentic_os.agent_gateway.contracts import ApprovalPolicy   # noqa: PLC0415
        from agentic_os.agent_gateway.sqlite_idempotency import SqliteIdempotencyStore   # noqa: PLC0415
        self.gw_authority = AuthorityGuard(SqliteEnvelopeStore(p("gateway_authority.db")), SqliteLedger(p("gateway_authority.db.usage")), clock=clock)
        self._ensure_envelopes()
        outbound_capabilities.register(self.registry, self.boundary, approval_policy=ApprovalPolicy.MANDATORY)
        self.audit = InMemoryAuditSink()
        self.gateway = AgentGateway(registry=self.registry, authorize=self._authorize, audit=self.audit, authority=self.gw_authority,
                                    authority_key=self._authority_key, idempotency=SqliteIdempotencyStore(p("gateway_idempotency.db")),
                                    **outbound_capabilities.gateway_kwargs(self.boundary))
        self.caller = GatewayCaller(self.gateway, lambda subject, tenant: GatewayPrincipal(Principal(subject, "service", (), tenant), client_id="w1", workspace=tenant))
        self.identity = SqliteIdentityStore(p("identity.db"))
        secrets = {k: v for k, v in (cfg.get("webhook_secrets") or {}).items()}
        self.inbox = DurableEventInbox(p("webhooks.db"), secrets=secrets, clock=clock)
        self.context_store = context_store
        self.config = W1Config(tenant=self.tenant, standing_policy_id=str(cfg.get("standing_policy_id", "")), crm_grant_id=str(cfg.get("crm_grant_id", "")),
                               consent_binding={"email": (cfg.get("routes") or {}).get("messaging.email", "")})
        ctx = context_resolver(context_store) if context_store is not None else (lambda cap, facts=None: _EmptyResolution(cap))
        meta = dict(cfg.get("meta_leads") or {})            # the simulated Meta Lead Retrieval read: leadgen id -> the lead (no Graph API here)
        fetch = (lambda leadgen_id: meta[leadgen_id]) if meta else None
        self.worker = LeadWorker(config=self.config, store=self.w1, call=self.caller, identity=self.identity, consent=self.consent, context=ctx, clock=clock,
                                 fetch_lead=fetch)
        self.queue = FollowupQueue(self.worker)
        self.sidekick = SidekickFollowup(self.worker, self.boundary)
        if app_store is not None:
            self._ensure_app()

    # ── plumbing ─────────────────────────────────────────────────────────────────────────────────────
    def _adapter(self, provider: str) -> Callable[[Any, str], HttpAdapter]:
        return lambda b, cred: HttpAdapter(self.mint, provider=provider, base_url=b.base_url, credential=cred, timeout=float(self.cfg.get("timeout_s", 8)))

    def attach(self, ext: Any) -> None:
        """Build another workflow over this service's boundary (W3). Its permissions and service subjects join the gateway's rules and its grants join each subject's
        stored envelope; its roles, timelines and capability descriptors are what the generic integration screens then read."""
        self.extensions.append(ext)
        self.permissions |= set(getattr(ext, "permissions", ()))
        self.service_subjects |= set(getattr(ext, "service_subjects", ()))
        self._ensure_envelopes()
        self._hub = None

    def claimed(self, effect: Any) -> bool:
        """Whether a workflow built over this one owns this effect, and so shows and decides it on its own card."""
        return any(getattr(ext, "owns", lambda e: False)(effect) for ext in self.extensions)

    def _authority_key(self, gp: GatewayPrincipal) -> str:
        return "w1/sidekick" if gp.subject.startswith("sidekick:") else f"w1/{gp.subject.split(':')[0]}"

    def _ensure_envelopes(self) -> None:
        from dataclasses import replace   # noqa: PLC0415
        from agentic_os.mission.authority import AuthorityEnvelope, AutonomyBudget, Grant   # noqa: PLC0415
        now = self.clock()
        grants = (Grant("comms.send", max_tier=2), Grant("crm.*", max_tier=1),
                  *(Grant(pattern, max_tier=tier) for ext in getattr(self, "extensions", ()) for pattern, tier in getattr(ext, "grants", ())))
        for subject in ("worker:w1", "scheduler:w1", "mission:w1", "sidekick:person", *(s for ext in getattr(self, "extensions", ()) for s in getattr(ext, "service_subjects", ()))):
            key = self._authority_key(GatewayPrincipal(Principal(subject, "service", (), self.tenant), workspace=self.tenant))
            cur = self.gw_authority.envelopes.get(key)
            if cur is not None and cur.expires_at > now + 30 * 86400 and {g.capability for g in cur.grants} >= {g.capability for g in grants}:
                continue
            env = AuthorityEnvelope(tenant=self.tenant, principal=subject, mission_id=key, goal="run workflow W1 through the outbound boundary",
                                    grants=grants, budget=AutonomyBudget(max_actions=1_000_000),
                                    issued_at=now, expires_at=now + 365 * 86400, revocation_epoch=self.gw_authority.envelopes.epoch(self.tenant))
            self.gw_authority.envelopes.put(env)

    def _authorize(self, principal: Principal, perm: str) -> bool:
        return perm in self.permissions and (principal.id in self.service_subjects or principal.id.startswith("sidekick:"))

    def _ensure_app(self) -> None:
        try:
            if self.app_store.current(self.tenant, APP_ID) is None:
                self.app_store.install(self.tenant, APP_DEFINITION, by="w1")
        except Exception:  # noqa: BLE001 - the projection is a convenience; the workflow does not depend on it
            self.app_store = None

    # ── what the generic integration UI reads (ui_api.IntegrationHub; docs/integrations/UI_CONTRACTS.md section 9) ──────────
    ROLES = (("crm", "Your customer records (CRM)", ("crm.person.upsert", "crm.opportunity.create", "crm.opportunity.update_stage"), ("twenty",)),
             ("messaging.email", "Email to your customers", ("comms.send",), ("gmail",)))

    def roles(self) -> List[Dict[str, Any]]:
        extra = self.cfg.get("role_providers") or {}
        own = [{"id": rid, "label": label, "capabilities": list(caps), "providers": list(extra.get(rid) or provs)} for rid, label, caps, provs in self.ROLES]
        return own + [r for ext in self.extensions for r in ext.roles()]

    def extra_capability_descriptors(self) -> List[Dict[str, Any]]:
        return [d for ext in self.extensions for d in ext.capability_descriptors()]

    def route(self, role: str) -> str:
        return self.w1.route(self.tenant, role)

    def set_route(self, role: str, binding_id: str, actor: str) -> None:
        self.w1.set_route(self.tenant, role, binding_id, actor=actor)

    def route_history(self, role: str) -> List[Dict[str, Any]]:
        return self.w1.route_rows(self.tenant, role)

    def queued_for(self, role: str, binding_id: str) -> List[Dict[str, Any]]:
        out = []
        for f in self.w1.followups(self.tenant):
            if f["state"] in ("planned", "awaiting_approval") and f["args"].get("binding_id") == binding_id and f"messaging.{f['args'].get('channel')}" == role:
                out.append({"kind": "followup", "id": f["id"], "consequence": "It is not sent through either connection. The workflow plans it again for the new one."})
        return out + [q for ext in self.extensions for q in ext.queued_for(role, binding_id)]

    @property
    def timelines(self) -> Dict[str, Any]:
        return {"lead": LeadTimeline(self), **{k: v for ext in self.extensions for k, v in ext.timelines.items()}}

    # ── which standing authority the workflow runs under ─────────────────────────────────────────────
    @property
    def hub(self) -> Any:
        from .ui_api import IntegrationHub   # noqa: PLC0415
        if getattr(self, "_hub", None) is None:
            self._hub = IntegrationHub(self)
        return self._hub

    def _alive(self, policy_id: str) -> bool:
        from .ui_contract import UiError   # noqa: PLC0415
        try:
            return bool(policy_id) and self.hub.get_policy(policy_id)["policy"]["state"] == "active"
        except UiError:
            return False

    def sync_authorizations(self) -> None:
        """The workflow plans its next follow-up under the newest permission the person has given that is on now and covers it (the person gives and takes
        back permissions on the generic screens, not here). One that was set explicitly and is still on is kept; one that was taken back, paused or has ended
        is replaced by another that is on, or by none, and then each message waits for the person's approval. What is already planned keeps what it was
        planned under, and the guard decides it again when it is due."""
        t = self.tenant
        mail, crm = self.w1.route(t, "messaging.email"), self.w1.route(t, "crm")
        if not self._alive(self.config.standing_policy_id):
            found = [p.policy_id for p in self.store.policies(t, mail) if mail and p.channel == "email" and "missing_info_request" in p.message_classes and self._alive(p.policy_id)]
            self.config.standing_policy_id = found[-1] if found else ""
        if not self._alive(self.config.crm_grant_id):
            found = [g.grant_id for g in self.bindings.grants(t, crm) if crm and self._alive(g.grant_id)]
            self.config.crm_grant_id = found[-1] if found else ""

    # ── the work ─────────────────────────────────────────────────────────────────────────────────────
    def work(self) -> Dict[str, Any]:
        """Drain the webhook inbox, advance every lead that can move (an approval may have landed), then project the result."""
        self.sync_authorizations()
        stats = self.worker.run_once(self.inbox)
        for lead in self.w1.leads(self.tenant):
            if lead["state"] not in ("identity_parked", "rejected"):
                self.worker.advance(lead["lead_id"], protocol="webhook")      # idempotent: a lead that waited for an approval moves on, a finished one does not change
        self.project()
        return stats

    def tick(self) -> List[dict]:
        self.sync_authorizations()
        out = self.queue.tick()
        self.project()
        return out

    def project(self) -> None:
        """Write each lead's state into the installed application, where the person sees it."""
        if self.app_store is None:
            return
        for lead in self.w1.leads(self.tenant):
            fus = self.w1.followups(self.tenant, lead_id=lead["lead_id"])
            q = lead["qualification"]
            values = {"name": lead["name"] or lead["email"], "email": lead["email"], "stage": lead["stage"] or ("NEW" if lead["opp_ref"] else lead["state"]),
                      "qualification": (f"{lead['state']} ({q['score']}/{q['max_score']})" if q else ""), "crm_person": lead["person_ref"], "crm_opportunity": lead["opp_ref"],
                      "follow_up": "; ".join(f"{f['args']['message_class']}: {f['state']}" for f in fus),
                      "last_receipt": next((f["receipt"]["effect_id"][:12] + " " + f["receipt"]["state"] for f in reversed(fus) if f.get("receipt")), "")}
            try:
                existing = {r["id"]: r for r in self.app_store.records(self.tenant, APP_ID, "leads", 500)}
                if lead["lead_id"] in existing:
                    r = existing[lead["lead_id"]]
                    if r["values"] != {**r["values"], **values}:
                        self.app_store.update(self.tenant, APP_ID, "leads", lead["lead_id"], values, revision=r["revision"], by="w1")
                else:
                    self.app_store.add(self.tenant, APP_ID, "leads", values, by="w1", record_id=lead["lead_id"])
            except Exception:  # noqa: BLE001
                continue

    def state(self) -> Dict[str, Any]:
        t = self.tenant
        leads = [{**{k: l[k] for k in ("lead_id", "name", "email", "state", "stage", "person_ref", "opp_ref", "source")}, "qualification": l["qualification"] and {
            "status": l["qualification"]["status"], "score": l["qualification"]["score"], "max_score": l["qualification"]["max_score"],
            "cites": l["qualification"]["criteria_cited"], "missing": l["qualification"].get("missing_fields", [])},
            "timeline": self.w1.timeline(t, l["lead_id"])} for l in self.w1.leads(t)]
        return {"tenant": t, "definition": __import__("agentic_os.integration.w1", fromlist=["DEFINITION"]).DEFINITION,
                "routes": {r: self.w1.route(t, r) for r in ("crm", "messaging.email")},
                "bindings": [{"id": b.binding_id, "provider": b.provider, "mode": b.mode.value, "environment": b.environment.value} for b in self.bindings.list(t)],
                "leads": leads, "followups": [{k: f[k] for k in ("id", "lead_id", "state", "code", "not_before")} | {"effect_id": f["effect_id"], "message_class": f["args"]["message_class"]}
                                              for f in self.w1.followups(t)],
                "pending_approvals": len(self.approvals.pending(t)), "inbox": self.inbox.counts(), "dead_letters": len(self.inbox.dlq()),
                "standing": [s for s in (self.standing.status(t, p.policy_id) for p in self.store.policies(t)) if s],
                "audit_chain_ok": self.approvals.verify_audit()}


class _EmptyResolution:
    """What a person with no context entries gets: nothing set, nothing applied."""

    def __init__(self, cap: str) -> None:
        self.capability_id, self.values, self.sources, self.applied, self.conventions = cap, {}, {}, [], []
        self.conflicts = self.discrepancies = self.skipped = self.objectives = []
        self.terms: Dict[str, str] = {}


# ═══ the lead timeline: the generic timeline screen's provider for W1 ═════════════════════════════════════
_LEAD_STATES = {"received": "Arrived", "identified": "Matched to a person", "qualified": "Scored", "needs_info": "Waiting for more detail", "identity_parked": "Held for you to decide",
                "rejected": "Rejected", "contacted": "Followed up", "converted": "Became a customer", "unqualified": "Not a fit"}


def _human(kind: str) -> str:
    return kind.replace("_", " ").capitalize()


def _event_words(kind: str, d: Mapping[str, Any]) -> Tuple[str, str, List[Tuple[str, str]]]:
    """``(title, tone, detail rows)`` for one timeline entry. A kind with no wording here is shown by its humanised name."""
    rows: List[Tuple[str, str]] = []
    rc = d.get("receipt") or {}
    if rc.get("state"):
        rows.append(("Result", str(rc["state"]).replace("_", " ")))
    if d.get("code") or rc.get("code"):
        rows.append(("Reason", str(d.get("code") or rc.get("code"))))
    if kind == "received":
        return "The lead arrived", "neutral", [("Came from", str(d.get("source", "")))]
    if kind == "identity_parked":
        return "Held: it may be someone you already know", "attention", [("Why", str(d.get("state", "")))]
    if kind == "identity_resolved":
        return "Matched to a person", "neutral", []
    if kind == "qualified":
        return f"Scored {d.get('score')} of {d.get('max_score')} against your criteria", "neutral", [("Criteria used", ", ".join(d.get("cites") or []))]
    if kind.startswith("crm_"):
        what = kind[4:].replace("_awaiting_approval", "").replace("_declined", "").replace("_not_done", "").replace("_", " ")
        if kind.endswith("_awaiting_approval"):
            return f"Waiting for your approval: write {what} to your CRM", "attention", []
        if kind.endswith("_declined"):
            return f"You said no to writing {what} to your CRM", "bad", rows
        if kind.endswith("_not_done"):
            return f"Writing {what} to your CRM did not happen", "bad", rows
        if kind == "crm_not_routed":
            return "No CRM connection is chosen, so nothing was written", "attention", []
        return f"Wrote {what} to your CRM", "good", rows + ([("In your CRM", str(d["ref"]))] if d.get("ref") else [])
    if kind == "followup_planned":
        return "A follow-up was planned", "neutral", [("Kind", str(d.get("klass", ""))), ("Not before", str(d.get("not_before") or "now")),
                                                     ("Covered by a standing permission", "yes" if d.get("standing") else "no: it needs your approval")]
    if kind == "followup_awaiting_approval":
        return "The follow-up is waiting for your approval", "attention", []
    if kind in ("followup_sent", "followup_confirmed"):
        return "The follow-up was sent", "good", rows
    if kind == "followup_rejected":
        return "You rejected the follow-up", "neutral", []
    if kind == "followup_superseded":
        return "The follow-up was dropped because the connection changed", "attention", []
    if kind == "followup_not_proposed":
        return "No follow-up was proposed", "neutral", [("Why", str(d.get("blocked", "")))]
    if kind.startswith("followup_"):
        return f"Follow-up: {kind[9:].replace('_', ' ')}", "neutral" if kind[9:] not in ("failed", "refused") else "bad", rows
    if kind == "converted":
        return f"The lead moved on to {d.get('stage')}", "good", rows
    if kind == "conversion_not_done":
        return f"The move to {d.get('stage')} did not happen", "bad", rows
    return _human(kind), "neutral", rows


class LeadTimeline:
    """What happened to each lead, in words (the generic timeline screen shows it; it knows nothing about leads)."""
    label, subject_label = "Leads", "Lead"

    def __init__(self, svc: "W1Service") -> None:
        self.svc = svc

    def _label(self, lead: Mapping[str, Any]) -> str:
        return lead["name"] or mask_subject(lead["email"]) or lead["lead_id"]

    def subjects(self, q: str = "") -> List[Dict[str, Any]]:
        t = self.svc.tenant
        out = [{"id": l["lead_id"], "label": self._label(l), "state": l["state"], "state_label": _LEAD_STATES.get(l["state"], _human(l["state"])), "updated_at": l["received_at"]}
               for l in self.svc.w1.leads(t)]
        if q:
            out = [x for x in out if q.lower() in x["label"].lower()]
        return sorted(out, key=lambda x: x["updated_at"] or 0, reverse=True)

    def events(self, lead_id: str) -> Optional[Dict[str, Any]]:
        t = self.svc.tenant
        lead = self.svc.w1.lead(lead_id)
        if lead is None:
            return None
        q = lead["qualification"]
        summary = [("Stage", lead["stage"] or lead["state"]), ("Came from", lead["source"])]
        if q:
            summary.append(("Score", f"{q['score']} of {q['max_score']}"))
        if lead["utm"]:
            summary.append(("Campaign", ", ".join(f"{k}: {v}" for k, v in sorted(lead["utm"].items()))))
        events = []
        for e in self.svc.w1.timeline(t, lead_id):
            title, tone, rows = _event_words(e["kind"], e["detail"])
            d = e["detail"]
            ref = ({"kind": "receipt", "id": d["receipt"]["effect_id"]} if (d.get("receipt") or {}).get("effect_id")
                   else {"kind": "approval", "id": d["effect"]} if d.get("effect") else None)
            events.append({"seq": e["seq"], "at": e["at"], "kind": e["kind"], "title": title, "tone": tone, "detail": [{"label": a, "value": b} for a, b in rows if b], "ref": ref})
        return {"subject": {"id": lead_id, "label": self._label(lead), "state": lead["state"], "state_label": _LEAD_STATES.get(lead["state"], _human(lead["state"])),
                            "summary": [{"label": a, "value": b} for a, b in summary if b]}, "events": events}


# ═══ the approval source: the app's own Approvals screen shows these cards ═══════════════════════════════
def _row(label: str, value: Any) -> Tuple[str, str]:
    return (label, "" if value is None else str(value))


def typed_card(card: Mapping[str, Any], e: Any, fu: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """``aos.approval-card/external-communication/v1`` for the UI: the card the guard built, plus the message, when it goes and the applicable authorization."""
    not_before = ((fu or {}).get("proposal") or {}).get("send_not_before_iso")
    standing = card.get("standing_authorization")
    return {**card,
            "message": {"text": e.payload.get("text"), "subject_line": e.payload.get("subject_line") or None, "message_class": e.message_class or None, "template": card.get("template")},
            "delivery": {"not_before_iso": not_before, "send": "scheduled" if not_before else "now", "quiet_hours": None, "within_quiet_hours": False},
            "authorization": {"kind": "per_action", "approving": "this message only",
                              "standing": {"policy_id": (standing or {}).get("policy_id"), "covered": bool((standing or {}).get("covered")), "code": (standing or {}).get("code"),
                                           "reason": (standing or {}).get("reason") or (None if standing else "No standing permission names this kind of message, so it needs you each time.")},
                              "shadow_policy_id": (standing or {}).get("policy_id") if (standing or {}).get("shadow") else None}}


class OutboundApprovalSource:
    """Plugs into ``ApprovalCenter.sources``: waiting cards for the effects a person must approve (a follow-up message, a CRM write), recent ones for what
    was decided, and the decision. Approving a follow-up goes through ``SidekickFollowup.apply`` (the approval is recorded for exactly that content, then
    the message is sent as an ordinary gateway call); approving a CRM write records the approval and lets the workflow carry on."""

    def __init__(self, svc: W1Service) -> None:
        self.svc = svc

    def _card_for(self, person: Any, effect_id: str) -> Optional[Any]:
        from agentic_os.projects.approval_center import Card   # noqa: PLC0415
        s, t = self.svc, self.svc.tenant
        row = s.approvals.get(t, effect_id)
        if row is None:
            return None
        e = effect_from_json(row["effect"])
        if s.claimed(e):                                   # a post is decided on its own card (the bytes, the channel, the label): not as a "write to your CRM"
            return None
        card = json.loads(row["card"] or "{}")
        fu = s.w1.followup_by_effect(effect_id)
        lead = s.w1.lead(fu["lead_id"]) if fu else s.w1.lead_by_email(t, e.subject) if e.subject else None
        waiting = row["status"] == "pending"
        rec = s.boundary.receipt(t, effect_id) if s.outbox.get(effect_id) else None
        state = "pending" if waiting else {"approved": "approved", "rejected": "rejected", "revoked": "rejected", "consumed": "executed_verified"}.get(row["status"], row["status"])
        if row["status"] in ("rejected", "revoked"):
            pass                                                                  # a person said no: that is the state, whatever a later refusal receipt says
        elif rec and rec["state"] in ("sent", "confirmed"):
            state = "executed_verified"
        elif rec and rec["state"] in ("unknown_outcome",):
            state = "outcome_unknown"
        elif rec and rec["state"] in ("refused", "failed"):
            state = "failed"
        words = {"pending": "Waiting for you", "approved": "Approved", "rejected": "Rejected", "executed_verified": "Done", "outcome_unknown": "Sent, outcome not confirmed", "failed": "Refused or failed"}[state]
        is_msg = bool(e.subject)
        title = (f"Send a follow-up to {mask_subject(e.subject)}" if is_msg else f"Write to your CRM: {e.operation.replace('crm.', '').replace('.', ' ')}")
        c = Card(source=SOURCE, id=effect_id, title=title, application="Lead pipeline (outbound)", state=state, state_words=words, tenant=t, requested_by=row["proposer"],
                 created_at=row["created"], expires_at=row["expires"] or None, waiting=waiting, digest=row["digest"] if waiting else "")
        ch: List[Tuple[str, str]] = []
        if is_msg:
            ch += [_row("Message", e.payload.get("text")), _row("To", mask_subject(e.subject)), _row("Channel", e.channel), _row("Kind of message", e.message_class or "not a routine class: needs you each time")]
        else:
            ch += [_row(k.replace("_", " ").capitalize(), v) for k, v in e.payload.items() if k != "lead_ref"] + [_row("Operation", e.operation)]
        b = card.get("binding", {})
        ch.append(_row("Connection", f"{b.get('provider')} via {b.get('mode')} ({b.get('environment')}), held by {b.get('holder_kind')}") if b.get("known") else _row("Connection", "unknown"))
        if is_msg:
            cost = card.get("cost", {})
            ch += [_row("Estimated cost", f"{cost.get('estimate_minor', 0)} minor units {cost.get('currency', '')}, metered by {cost.get('metered_by')} ({cost.get('source')})"),
                   _row("Provider window", ("inside the %sh window" % card["window"].get("window_hours")) if card.get("window", {}).get("in_window") else
                        ("outside the window" if card.get("window", {}).get("applies") else "no window rule on this provider")),
                   _row("Template", (card.get("template") or {}).get("status")),
                   _row("Consent", f"{card.get('consent', {}).get('status')} for {e.purpose} on {e.channel}" + (f" ({card['consent'].get('reason')})" if card.get("consent", {}).get("reason") else "")),
                   _row("Provider rules", "allowed" if card.get("provider_policy", {}).get("allowed") else f"refused: {card.get('provider_policy', {}).get('code')}"),
                   _row("A standing grant", "would cover this" if (card.get("standing_authorization") or {}).get("covered") else "does not cover this: you decide each time")]
        if fu:
            prov = fu["proposal"].get("provenance") or {}
            ch.append(_row("Why this was proposed", "; ".join(f"{x.get('key')}: {x.get('effect') or x.get('value')}" for x in prov.get("entries", [])) or "no entries of yours applied; platform defaults"))
            ch.append(_row("When", fu["proposal"].get("send_not_before_iso") or "now"))
        if lead and lead.get("qualification"):
            q = lead["qualification"]
            ch.append(_row("Qualification", f"{lead['state']}: {q['score']} of {q['max_score']}; your criteria {', '.join(q['criteria_cited'])}"))
        if card.get("blocking"):
            ch.append(_row("Cannot be sent as it stands", ", ".join(card["blocking"])))
        c.changes = [x for x in ch if x[1]]
        if is_msg and card:
            c.typed = typed_card(card, e, fu)
        c.technical = json.dumps({"effect_id": effect_id, "content_digest": row["digest"], "operation": e.operation, "binding_id": e.binding_id}, indent=2)
        c.decisions = (["reject"] if (card.get("blocking") and is_msg) else ["approve", "reject"]) if waiting else []
        if waiting and card.get("blocking") and is_msg:
            c.blocked = "It cannot be sent as it stands: " + ", ".join(card["blocking"])
        if not waiting and rec:
            c.outcome = [x for x in (("Result", words), ("Decided by", row["approver"]), ("State at the provider", rec["state"]), ("Authority", f"{rec['authority']['kind']} {rec['authority']['id']}"),
                                    ("Provider reference", rec["provider_ref"]), ("Code", rec["code"])) if x[1]]
        return c

    def cards(self, person: Any, *, recent: int = 20) -> Tuple[List[Any], List[Any]]:
        t = self.svc.tenant
        waiting = [self._card_for(person, p["effect_id"]) for p in self.svc.approvals.pending(t)]
        with self.svc.approvals._db.tx() as c:
            ids = [r["effect_id"] for r in c.execute("SELECT effect_id FROM approvals WHERE tenant=? AND status!='pending' ORDER BY created DESC LIMIT ?", (t, recent))]
        return [c for c in waiting if c], [c for c in (self._card_for(person, i) for i in ids) if c]

    def card(self, person: Any, record_id: str) -> Optional[Any]:
        return self._card_for(person, record_id)

    def decide(self, person: Any, record_id: str, *, decision: str, digest: str) -> None:
        s, t = self.svc, self.svc.tenant
        who = f"person:{person.principal}"
        row = s.approvals.get(t, record_id)
        if row is not None and s.claimed(effect_from_json(row["effect"])):
            raise PermissionError("this belongs to another workflow's card: decide it there")
        fu = s.w1.followup_by_effect(record_id)
        if decision == "reject":
            if fu:
                s.sidekick.reject(record_id, person=who)
            else:
                s.boundary.reject(t, record_id, approver=who)
        elif fu:
            s.sidekick.apply(record_id, person=who)
        else:
            s.boundary.approve(t, record_id, approver=who)
        s.work()


# ═══ the person's routes ══════════════════════════════════════════════════════════════════════════════
def mount(app: Any, svc: W1Service, require_person: Callable[[Any], Any]) -> Dict[str, Any]:
    from fastapi import Body, HTTPException, Request   # noqa: PLC0415
    from agentic_os.app_kit.route_authz import RoutePolicy   # noqa: PLC0415
    why = "only the person who opened the installed app from its launcher: the session the local gate validated"
    policies: Dict[str, Any] = {}

    def changing(route: str, name: str) -> None:
        policies[route] = RoutePolicy(name, "human_only", permission="writes:decide", rationale=why)

    @app.get("/api/integrations/w1/state")
    def _state(request: Request) -> Dict[str, Any]:
        require_person(request)
        return svc.state()

    @app.get("/api/integrations/w1/receipts")
    def _receipts(request: Request) -> Dict[str, Any]:
        require_person(request)
        t = svc.tenant
        with svc.outbox._db.tx() as c:
            ids = [r["effect_id"] for r in c.execute("SELECT effect_id FROM effects WHERE tenant=? ORDER BY created_at", (t,))]
        return {"receipts": [svc.boundary.receipt(t, i) for i in ids], "audit": [{k: r[k] for k in ("seq", "entry_point", "capability", "phase", "code")} for r in svc.approvals.audit_rows(t)]}

    @app.post("/api/integrations/w1/work")
    def _work(request: Request) -> Dict[str, Any]:
        require_person(request)
        return {"processed": svc.work(), "state": svc.state()}
    changing("POST /api/integrations/w1/work", "w1.work")

    @app.post("/api/integrations/w1/tick")
    def _tick(request: Request) -> Dict[str, Any]:
        require_person(request)
        return {"dispatched": [{"id": f["id"], "state": f["state"], "code": f["code"]} for f in svc.tick()]}
    changing("POST /api/integrations/w1/tick", "w1.tick")

    # The W1 routes below are thin wrappers over the generic hub (ui_api.IntegrationHub): the same code answers /api/integrations/v1/..., so a person's
    # screen and these routes can never disagree. W1's only own part is naming the policy it runs under (``svc.config``).
    from . import ui_api   # noqa: PLC0415
    from .ui_contract import UiError   # noqa: PLC0415
    hub = ui_api.IntegrationHub(svc)

    def via_hub(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except UiError as e:
            raise HTTPException(e.status, e.body()) from None

    @app.post("/api/integrations/w1/standing")
    def _standing(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        person = require_person(request)
        _, out = via_hub(lambda: hub.create_policy({**body, "authority": "standing_policy"}, f"person:{person.principal}"))
        svc.config.standing_policy_id = out["policy"]["policy_id"]
        return {"policy": svc.standing.status(svc.tenant, out["policy"]["policy_id"])}
    changing("POST /api/integrations/w1/standing", "w1.standing_write")

    @app.post("/api/integrations/w1/standing/{policy_id}/revoke")
    def _revoke(policy_id: str, request: Request) -> Dict[str, Any]:
        person = require_person(request)
        via_hub(lambda: hub.revoke_policy(policy_id, {"reason": "revoked on the screen"}, f"person:{person.principal}"))
        return {"policy": svc.standing.status(svc.tenant, policy_id)}
    changing("POST /api/integrations/w1/standing/{policy_id}/revoke", "w1.standing_revoke")

    @app.post("/api/integrations/w1/crm-grant")
    def _crm_grant(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        """The person lets CRM writes of one connection run without a card each (the terms grant of the binding store: operations, uses, expiry)."""
        person = require_person(request)
        gid = str(body.get("grant_id", "g-crm"))
        _, out = via_hub(lambda: hub.create_policy(
            {"authority": "terms_grant", "policy_id": gid, "binding_id": str(body.get("binding_id", "")),
             "operations": ["crm.person.upsert", "crm.opportunity.create", "crm.opportunity.update_stage"], "max_calls": int(body.get("max_calls", 50)), "spend_limit_minor": 0,
             "currency": "USD", "expires_at": str(body.get("expires_at", "2099-01-01T00:00:00Z"))}, f"person:{person.principal}"))
        svc.config.crm_grant_id = gid
        return {"grant_id": gid, "binding_id": out["policy"]["binding"]["binding_id"]}
    changing("POST /api/integrations/w1/crm-grant", "w1.crm_grant")

    @app.post("/api/integrations/w1/kill")
    def _kill(request: Request) -> Dict[str, Any]:
        person = require_person(request)
        via_hub(lambda: hub.set_kill_switch({"on": True, "reason": "kill switch on the screen"}, f"person:{person.principal}"))
        return {"halted": True}
    changing("POST /api/integrations/w1/kill", "w1.kill")

    @app.post("/api/integrations/w1/suppress")
    def _suppress(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        person = require_person(request)
        email = str(body.get("email", "")).strip().lower()
        if "@" not in email:
            raise HTTPException(422, {"error": "invalid", "detail": "body: {email}"})
        svc.consent.suppress(svc.tenant, email, "email", reason=str(body.get("reason", "asked not to be contacted"))[:100], source=f"person:{person.principal}", evidence_ref="screen")
        return {"suppressed": email}
    changing("POST /api/integrations/w1/suppress", "w1.suppress")

    @app.post("/api/integrations/w1/reconcile")
    def _reconcile(request: Request) -> Dict[str, Any]:
        person = require_person(request)
        return {"reconciled": via_hub(lambda: hub.reconcile_all({}, f"person:{person.principal}"))[1]["reconciled"]}
    changing("POST /api/integrations/w1/reconcile", "w1.reconcile")
    policies.update(ui_api.mount(app, hub, require_person))          # the generic routes, alongside (docs/integrations/UI_CONTRACTS.md)
    return policies


def load_config(root: str) -> Dict[str, Any]:
    return json.load(open(os.path.join(root, "w1.json")))


def install_from_env(app: Any, *, center: Any, app_store: Any, context_store: Any, require_person: Callable[[Any], Any],
                     env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Opt-in wiring (``AGENTIC_OS_W1_DIR``). Returns the route policies to merge, ``{}`` when the service is not configured."""
    env = os.environ if env is None else env
    root = (env.get(ENV_DIR) or "").strip()
    if not root or not os.path.exists(os.path.join(root, "w1.json")):
        return {}
    svc = W1Service(root, load_config(root), app_store=app_store, context_store=context_store)
    app.state.w1 = svc
    gw = getattr(app.state, "governed_writes", None)
    if gw is not None:
        gw.halted = svc.approvals.halted            # one kill switch: a halted tenant's approved governed writes are not performed either
    if center is not None:
        center.sources[SOURCE] = OutboundApprovalSource(svc)
    return mount(app, svc, require_person)


def register_context(registry: Any, env: Optional[Mapping[str, str]] = None) -> bool:
    """When W1 is configured, the capabilities whose keys it reads (qualification, customer messages) join the Sidekick registry, so the person can set them
    on the 'Your context' screens. Done before those screens are mounted."""
    env = os.environ if env is None else env
    if not (env.get(ENV_DIR) or "").strip():
        return False
    context_keys.register_all(registry, replace=True)
    return True
