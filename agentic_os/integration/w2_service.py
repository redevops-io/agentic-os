"""W2 (omnichannel customer communication through Chatwoot) as a running service of the installed app: the stores, the boundary, the gateway and the worker built from one
directory, the approval source that puts the reply cards on the app's own Approvals screen, the conversation timeline for the generic timeline screen, and the generic
integration routes (``/api/integrations/v1``, ``ui_api``). **No route and no screen of its own**: a person gives and takes back permissions, reads receipts and switches the
connection on the screens the contract already defines.

Opt-in: ``AGENTIC_OS_W2_DIR`` names a directory that holds ``w2.json``. Nothing is mounted without it.

* Webhooks are NOT mounted here (the installed app's capability gate admits only the person's own session). ``w2_receiver`` serves the real webhook route and inbox in its own process
  over the same inbox file; this service reads that inbox. A hosted deployment mounts ``webhook_route.install_from_env``.
* The service drains the inbox in a background thread (``AGENTIC_OS_W2_INTERVAL`` seconds, default 3; ``0`` turns it off) and again after every decision a person takes on a card.
* ``w1_service`` and this service both mount the generic routes: run one workflow service per installation until the hub is shared (docs/integrations/W2.md, "not done").
* The secrets in ``w2.json`` are a file-backed stand-in for a credential broker. Everything here is fixture-tested: Chatwoot is ``chatwoot_sim`` in the demonstration.
"""
# No ``from __future__ import annotations``: FastAPI resolves the route handlers' annotations from the enclosing scope.
import json
import os
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from agentic_os.agent_gateway import outbound_capabilities
from agentic_os.agent_gateway.contracts import ApprovalPolicy, GatewayPrincipal
from agentic_os.agent_gateway.gateway import AgentGateway, InMemoryAuditSink
from agentic_os.agent_gateway.registry import CapabilityRegistry
from agentic_os.agent_gateway.sqlite_idempotency import SqliteIdempotencyStore
from agentic_os.mission.authority import AuthorityGuard, AuthorityEnvelope, AutonomyBudget, Grant, SqliteEnvelopeStore, SqliteLedger
from agentic_os.overlays import Principal

from . import context_keys
from .approval_card import mask_subject
from .bindings import BindingStore
from .chatwoot_adapter import ChatwootAdapter
from .consent_store import ConsentStore
from .durable_inbox import DurableEventInbox
from .identity_graph import SqliteIdentityStore
from .outbound import BoundaryGuard, OutboundApprovals, OutboundBoundary, TicketMint, effect_from_json
from .outbox import EffectOutbox
from .provider_policy_table import PolicyEnforcer, QuotaLedger, load_provider_policies
from .standing_authorization import StandingAuthorizer, StandingStore
from .w1 import GatewayCaller, context_resolver
from .w1_service import FileSecrets, _EmptyResolution, _binding, _human, _row, typed_card
from .w2 import ConversationDirectory, ConversationRules, ConversationStore, InboxWorker, ReplyQueue, SidekickReply, W2Config
from .w2_drafts import InfoRequest

ENV_DIR = "AGENTIC_OS_W2_DIR"
ENV_INTERVAL = "AGENTIC_OS_W2_INTERVAL"
SOURCE = "inbox"                                    # the approval-center source id of this service's cards
SERVICE_SUBJECTS = ("worker:w2", "scheduler:w2", "mission:w2")
PERMISSIONS = ("comms.send", "support.write")
ROLE = "chat.inbox"


def load_config(root: str) -> Dict[str, Any]:
    return json.load(open(os.path.join(root, "w2.json")))


class W2Service:
    def __init__(self, root: str, cfg: Mapping[str, Any], *, context_store: Any = None, clock: Callable[[], float] = time.time, drafter: Any = None,
                 transport: Any = None) -> None:
        self.root, self.cfg, self.clock = root, dict(cfg), clock
        self.tenant = str(cfg.get("tenant", "local"))
        p = lambda n: os.path.join(root, n)                       # noqa: E731
        self.consent = ConsentStore(p("consent.db"), clock=clock)
        self.bindings = BindingStore(p("bindings.db"), clock=clock)
        self.quota = QuotaLedger(p("quota.db"))
        self.policies = PolicyEnforcer(load_provider_policies(), self.quota, clock=clock)
        self.authority = AuthorityGuard(SqliteEnvelopeStore(p("authority.db")), SqliteLedger(p("authority.db.usage")), clock=clock)
        self.store = StandingStore(p("standing.db"), clock=clock)
        self.w2 = ConversationStore(p("w2.db"), clock=clock)
        self.rules = ConversationRules(self.w2)
        self.standing = StandingAuthorizer(self.store, self.authority, self.bindings, directory=ConversationDirectory(self.w2), clock=clock)
        self.approvals = OutboundApprovals(p("outbound.db"), clock=clock, ttl_s=float(cfg.get("approval_ttl_s", 3600)))
        self.guard = BoundaryGuard(approvals=self.approvals, bindings=self.bindings, policies=self.policies, consent=self.consent, clock=clock, standing=self.standing,
                                   rules=(self.rules,), inbound_oracle=self.rules.oracle)
        self.outbox = EffectOutbox(p("outbox.db"), clock=clock, require_guard=True)
        self.mint = TicketMint()
        for b in cfg.get("bindings", []):
            if self.bindings.get(self.tenant, b["id"]) is None:
                self.bindings.put(_binding(b, self.tenant), actor="setup")
        for role, bid in (cfg.get("routes") or {}).items():
            if not self.w2.route(self.tenant, role):
                self.w2.set_route(self.tenant, role, bid, actor="setup")
        self.secrets = FileSecrets(p("secrets.json"))
        from .provider_status import ProviderStatusService   # noqa: PLC0415
        self.status = ProviderStatusService(p("integration_status.db"), self.bindings, self.secrets, standing=self.standing, clock=clock)
        self.idempotency_path = p("ui_idempotency.db")
        self._transport = transport
        self.owners = {str(k).lower(): int(v) for k, v in (cfg.get("owners") or {}).items()}
        self.adapters = {"chatwoot": self._adapter}
        self.boundary = OutboundBoundary(guard=self.guard, outbox=self.outbox, approvals=self.approvals, mint=self.mint, adapters=self.adapters, secrets=self.secrets, clock=clock)
        self.registry = CapabilityRegistry()
        self.gw_authority = AuthorityGuard(SqliteEnvelopeStore(p("gateway_authority.db")), SqliteLedger(p("gateway_authority.db.usage")), clock=clock)
        self._ensure_envelopes()
        outbound_capabilities.register(self.registry, self.boundary, approval_policy=ApprovalPolicy.MANDATORY)
        self.audit = InMemoryAuditSink()
        self.gateway = AgentGateway(registry=self.registry, authorize=self._authorize, audit=self.audit, authority=self.gw_authority, authority_key=self._authority_key,
                                    idempotency=SqliteIdempotencyStore(p("gateway_idempotency.db")), **outbound_capabilities.gateway_kwargs(self.boundary))
        self.caller = GatewayCaller(self.gateway, lambda subject, tenant: GatewayPrincipal(Principal(subject, "service", (), tenant), client_id="w2", workspace=tenant))
        self.identity = SqliteIdentityStore(p("identity.db"))
        self.inbox = DurableEventInbox(p("webhooks.db"), secrets=dict(cfg.get("webhook_secrets") or {}), clock=clock)
        self.context_store = context_store
        self.config = W2Config(tenant=self.tenant, standing_policy_id=str(cfg.get("standing_policy_id", "")), note_grant_id=str(cfg.get("note_grant_id", "")),
                               assign_grant_id=str(cfg.get("assign_grant_id", "")), owners=self.owners, declared_costs={k: int(v) for k, v in (cfg.get("declared_costs") or {}).items()},
                               info_requests=tuple(InfoRequest(i["id"], tuple(i["topic_words"]), i["present_pattern"], i["ask"], i.get("noun", "order")) for i in (cfg.get("info_requests") or [])))
        ctx = context_resolver(context_store) if context_store is not None else (lambda cap, facts=None: _EmptyResolution(cap))
        self.worker = InboxWorker(config=self.config, store=self.w2, call=self.caller, identity=self.identity, consent=self.consent, context=ctx, clock=clock, drafter=drafter,
                                  approvals=self.boundary, environment_of=self._environment_of)
        self.queue = ReplyQueue(self.worker)
        self.sidekick = SidekickReply(self.worker, self.boundary)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ── plumbing ─────────────────────────────────────────────────────────────────────────────────────
    def _adapter(self, b: Any, cred: str) -> ChatwootAdapter:
        return ChatwootAdapter(self.mint, base_url=b.base_url, credential=cred, timeout=float(self.cfg.get("timeout_s", 8)), transport=self._transport,
                               echo_verified=bool(self.cfg.get("echo_verified", False)), owners=self.owners)

    def _environment_of(self, binding_id: str) -> str:
        b = self.bindings.get(self.tenant, binding_id)
        return b.environment.value if b is not None else "production"          # an unknown connection is treated as the most restricted

    def _authority_key(self, gp: GatewayPrincipal) -> str:
        return "w2/sidekick" if gp.subject.startswith("sidekick:") else f"w2/{gp.subject.split(':')[0]}"

    def _ensure_envelopes(self) -> None:
        now = self.clock()
        for subject in (*SERVICE_SUBJECTS, "sidekick:person"):
            key = self._authority_key(GatewayPrincipal(Principal(subject, "service", (), self.tenant), workspace=self.tenant))
            cur = self.gw_authority.envelopes.get(key)
            if cur is not None and cur.expires_at > now + 30 * 86400:
                continue
            env = AuthorityEnvelope(tenant=self.tenant, principal=subject, mission_id=key, goal="run workflow W2 through the outbound boundary",
                                    grants=(Grant("comms.send", max_tier=2), Grant("support.*", max_tier=2)), budget=AutonomyBudget(max_actions=1_000_000),
                                    issued_at=now, expires_at=now + 365 * 86400, revocation_epoch=self.gw_authority.envelopes.epoch(self.tenant))
            self.gw_authority.envelopes.put(env)

    @staticmethod
    def _authorize(principal: Principal, perm: str) -> bool:
        return perm in PERMISSIONS and (principal.id in SERVICE_SUBJECTS or principal.id.startswith("sidekick:"))

    # ── what the generic integration UI reads (ui_api.IntegrationHub; docs/integrations/UI_CONTRACTS.md section 9) ──────────
    ROLES = ((ROLE, "Your customer inbox", ("comms.send", "support.note.create", "support.conversation.assign", "support.conversation.set_status"), ("chatwoot",)),)

    def roles(self) -> List[Dict[str, Any]]:
        extra = self.cfg.get("role_providers") or {}
        return [{"id": rid, "label": label, "capabilities": list(caps), "providers": list(extra.get(rid) or provs)} for rid, label, caps, provs in self.ROLES]

    def route(self, role: str) -> str:
        return self.w2.route(self.tenant, role)

    def set_route(self, role: str, binding_id: str, actor: str) -> None:
        self.w2.set_route(self.tenant, role, binding_id, actor=actor)

    def route_history(self, role: str) -> List[Dict[str, Any]]:
        return self.w2.route_rows(self.tenant, role)

    def queued_for(self, role: str, binding_id: str) -> List[Dict[str, Any]]:
        out = []
        for pl in self.w2.plans(self.tenant):
            if pl["state"] not in ("sent", "refused", "failed", "rejected", "superseded", "canceled", "handled_by_person", "outcome_unknown", "escalated") \
                    and pl["note_args"].get("binding_id") == binding_id and role == ROLE:
                out.append({"kind": "reply" if pl["kind"] == "reply" else "escalation", "id": pl["id"],
                            "consequence": "It is not sent through either connection. The conversation is answered again from the next customer message on the new one."})
        return out

    @property
    def timelines(self) -> Dict[str, Any]:
        return {"conversation": ConversationTimeline(self)}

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
        """The workflow plans its next replies under the newest permission the person has given that is on now and covers them. One that was taken back, paused or has ended is
        replaced by another that is on, or by none, and then each reply waits for the person's approval. What is already planned keeps what it was planned under."""
        t, inbox = self.tenant, self.w2.route(self.tenant, ROLE)
        if not self._alive(self.config.standing_policy_id):
            found = [x.policy_id for x in self.store.policies(t, inbox) if inbox and x.recipient_selector in ("support_contacts", "inbound_leads") and self._alive(x.policy_id)]
            self.config.standing_policy_id = found[-1] if found else ""
        for attr, ops in (("note_grant_id", "support.note.create"), ("assign_grant_id", "support.conversation.assign")):
            if not self._alive(getattr(self.config, attr)):
                found = [g.grant_id for g in self.bindings.grants(t, inbox) if inbox and ops in g.operations and self._alive(g.grant_id)]
                setattr(self.config, attr, found[-1] if found else "")

    # ── the work ─────────────────────────────────────────────────────────────────────────────────────
    def work(self) -> Dict[str, int]:
        """Drain the webhook inbox, then give every plan that waits for something a turn (an approval may have landed)."""
        self.sync_authorizations()
        stats = self.worker.run_once(self.inbox)
        for pl in self.w2.plans(self.tenant):
            if pl["state"] in ("new", "note_awaiting_approval", "note_unknown", "assign_awaiting_approval", "drafted", "awaiting_approval"):
                self.worker.advance_plan(pl["id"], protocol="webhook")
        return stats

    def tick(self) -> List[dict]:
        self.sync_authorizations()
        return self.queue.tick()

    def start(self, interval_s: float = 3.0) -> None:
        if interval_s <= 0 or self._thread is not None:
            return

        def loop() -> None:
            while not self._stop.wait(interval_s):
                try:
                    self.work()
                except Exception:  # noqa: BLE001 - a failing pass is retried at the next one; the inbox keeps what it could not process
                    pass
        self._thread = threading.Thread(target=loop, name="w2-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def state(self) -> Dict[str, Any]:
        t = self.tenant
        return {"tenant": t, "routes": {ROLE: self.w2.route(t, ROLE)},
                "conversations": [{k: c[k] for k in ("ref", "channel", "name", "state", "last_inbound_at")} for c in self.w2.conversations(t)],
                "plans": [{k: pl[k] for k in ("id", "ref", "kind", "state", "code")} for pl in self.w2.plans(t)],
                "pending_approvals": len(self.approvals.pending(t)), "inbox": self.inbox.counts(), "dead_letters": len(self.inbox.dlq()), "audit_chain_ok": self.approvals.verify_audit()}


# ═══ the conversation timeline: the generic timeline screen's provider for W2 ═════════════════════════════
_CONV_STATES = {"open": "Open", "opted_out": "Asked not to be contacted", "identity_parked": "Held: may be someone you know", "closed": "Closed"}


def _event_words(kind: str, d: Mapping[str, Any]) -> Tuple[str, str, List[Tuple[str, str]]]:
    rc = d.get("receipt") or {}
    rows: List[Tuple[str, str]] = []
    if rc.get("state"):
        rows.append(("Result", str(rc["state"]).replace("_", " ")))
    if d.get("code") or rc.get("code"):
        rows.append(("Reason", str(d.get("code") or rc.get("code"))))
    if kind == "message_received":
        return "The customer wrote", "neutral", [("On", str(d.get("channel", "")))]
    if kind == "opted_out":
        return "They asked not to be contacted: nothing more will be sent", "attention", [("Recorded before anything else was done", "yes")]
    if kind == "draft_made":
        return "A reply was drafted", "neutral", [("Kind", str(d.get("draft_kind", ""))), ("Written by", "a model, not verified" if d.get("provenance") == "model_interpretation" else "a fixed template and your entries"),
                                                  ("Your entries applied", ", ".join(d.get("entries") or []) or "none")]
    if kind == "note_awaiting_approval":
        return "Waiting for you: write the draft as a private note", "attention", []
    if kind == "draft_note_written":
        return "The draft is in your inbox as a private note (the customer cannot see it)", "good", rows
    if kind == "reply_awaiting_approval":
        return "The reply is waiting for your approval", "attention", []
    if kind == "reply_sent":
        return "The reply was sent", "good", rows
    if kind in ("reply_refused", "reply_failed", "reply_rejected"):
        return {"reply_refused": "The reply was not allowed to go", "reply_failed": "The reply did not go", "reply_rejected": "You said no to the reply"}[kind], "bad", rows
    if kind == "reply_outcome_unknown":
        return "The reply went out but was not confirmed: nothing will send it again", "attention", rows
    if kind == "escalated":
        return "Handed to a person", "attention", [("Why", str(d.get("reason", ""))), ("To", str(d.get("owner") or "your inbox"))]
    if kind == "assigned":
        return f"Assigned to {d.get('owner')}", "good", rows
    if kind == "person_replied":
        return "A person answered in the inbox: drafts that were waiting were withdrawn", "neutral", []
    if kind == "note_not_written":
        return "The draft note went out but was not confirmed: nothing will write it again", "attention", rows
    if kind in ("plan_superseded", "plan_canceled", "plan_handled_by_person", "plan_rejected"):
        return {"plan_superseded": "A waiting reply was dropped", "plan_canceled": "A waiting reply was cancelled", "plan_handled_by_person": "A waiting reply was withdrawn",
                "plan_rejected": "You rejected the reply"}[kind], "neutral", [("Why", str(d.get("why") or ""))]
    if kind == "identity_parked":
        return "Held: it may be someone you already know", "attention", [("Why", str(d.get("state", "")))]
    if kind == "older_message_not_answered":
        return "An older message arrived late and was not answered over the newer one", "neutral", []
    if kind == "resume_requested":
        return "The customer asked to receive messages again: a person decides", "attention", []
    if kind == "inbox_not_routed":
        return "No inbox connection is chosen, so nothing was done", "attention", []
    return _human(kind), "neutral", rows


class ConversationTimeline:
    """What happened in each conversation, in words (the generic timeline screen shows it; it knows nothing about conversations)."""
    label, subject_label = "Conversations", "Conversation"

    def __init__(self, svc: W2Service) -> None:
        self.svc = svc

    def _label(self, c: Mapping[str, Any]) -> str:
        return f"{c['name'] or mask_subject(c['subject']) or c['ref']} ({c['channel']})"

    def subjects(self, q: str = "") -> List[Dict[str, Any]]:
        out = [{"id": c["ref"].replace("/", "-"), "label": self._label(c), "state": c["state"], "state_label": _CONV_STATES.get(c["state"], _human(c["state"])), "updated_at": c["updated"]}
               for c in self.svc.w2.conversations(self.svc.tenant)]
        if q:
            out = [x for x in out if q.lower() in x["label"].lower()]
        return sorted(out, key=lambda x: x["updated_at"] or 0, reverse=True)

    def events(self, subject_id: str) -> Optional[Dict[str, Any]]:
        t = self.svc.tenant
        ref = subject_id.replace("-", "/", 1)                                  # a subject id travels in a URL path: "1-42" for the conversation "1/42"
        c = self.svc.w2.conversation(t, ref)
        if c is None:
            return None
        summary = [("Channel", c["channel"]), ("Contact", mask_subject(c["subject"])), ("Last message from them", time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(c["last_inbound_at"])) if c["last_inbound_at"] else "")]
        events = []
        for e in self.svc.w2.timeline(t, ref):
            title, tone, rows = _event_words(e["kind"], e["detail"])
            d = e["detail"]
            plan = self.svc.w2.plan(d["plan"]) if d.get("plan") else None
            eff = None
            if plan:
                a = (plan["reply_args"] if e["kind"].startswith("reply") else plan["note_args"]) or plan["note_args"]
                from .outbound import effect_id_for   # noqa: PLC0415
                eff = effect_id_for(t, str(a["binding_id"]), str(a["idempotency_key"]))
            ref_ = ({"kind": "receipt", "id": d["receipt"]["effect_id"]} if (d.get("receipt") or {}).get("effect_id") else
                    {"kind": "approval", "id": eff} if eff and "awaiting_approval" in e["kind"] else None)
            events.append({"seq": e["seq"], "at": e["at"], "kind": e["kind"], "title": title, "tone": tone, "detail": [{"label": a, "value": b} for a, b in rows if b], "ref": ref_})
        return {"subject": {"id": subject_id, "label": self._label(c), "state": c["state"], "state_label": _CONV_STATES.get(c["state"], _human(c["state"])),
                            "summary": [{"label": a, "value": b} for a, b in summary if b]}, "events": events}


# ═══ the approval source: the app's own Approvals screen shows these cards ═══════════════════════════════
class InboxApprovalSource:
    """Plugs into ``ApprovalCenter.sources``: waiting cards for what a person must approve (a reply, a private note, an assignment, a status change), recent ones for what was
    decided, and the decision. Approving goes through ``SidekickReply.apply`` (the approval is recorded for exactly that content, then the work carries on as an ordinary gateway call)."""

    def __init__(self, svc: W2Service) -> None:
        self.svc = svc

    def _card_for(self, person: Any, effect_id: str) -> Optional[Any]:
        from agentic_os.projects.approval_center import Card   # noqa: PLC0415
        s, t = self.svc, self.svc.tenant
        row = s.approvals.get(t, effect_id)
        if row is None:
            return None
        e = effect_from_json(row["effect"])
        card = json.loads(row["card"] or "{}")
        plan = s.w2.plan_by_effect(t, effect_id)
        conv = s.w2.conversation(t, str(e.payload.get("conversation_ref") or ""))
        waiting = row["status"] == "pending"
        rec = s.boundary.receipt(t, effect_id) if s.outbox.get(effect_id) else None
        state = "pending" if waiting else {"approved": "approved", "rejected": "rejected", "revoked": "rejected", "consumed": "executed_verified"}.get(row["status"], row["status"])
        if row["status"] in ("rejected", "revoked"):
            pass
        elif rec and rec["state"] in ("sent", "confirmed"):
            state = "executed_verified"
        elif rec and rec["state"] == "unknown_outcome":
            state = "outcome_unknown"
        elif rec and rec["state"] in ("refused", "failed"):
            state = "failed"
        words = {"pending": "Waiting for you", "approved": "Approved", "rejected": "Rejected", "executed_verified": "Done", "outcome_unknown": "Sent, outcome not confirmed",
                 "failed": "Refused or failed"}[state]
        is_msg = e.operation == "chat.message.send"
        who = (conv["name"] if conv and conv["name"] else mask_subject(e.subject)) if conv or e.subject else "this conversation"
        title = {"chat.message.send": f"Send a reply to {who} on {e.channel}", "support.note.create": f"Write a private draft note for {who}",
                 "support.conversation.assign": f"Hand {who}'s conversation to {e.payload.get('assignee')}",
                 "support.conversation.set_status": f"Mark {who}'s conversation {e.payload.get('status')}"}.get(e.operation, e.operation)
        c = Card(source=SOURCE, id=effect_id, title=title, application="Customer inbox (outbound)", state=state, state_words=words, tenant=t, requested_by=row["proposer"],
                 created_at=row["created"], expires_at=row["expires"] or None, waiting=waiting, digest=row["digest"] if waiting else "")
        ch: List[Tuple[str, str]] = []
        if is_msg:
            ch += [_row("Message", e.payload.get("text")), _row("To", who), _row("Channel", e.channel), _row("Kind of message", e.message_class or "not a routine class: needs you each time")]
        elif e.operation == "support.note.create":
            ch += [_row("Private note (agents only, the customer never sees it)", e.payload.get("body"))]
        else:
            ch += [_row(k.replace("_", " ").capitalize(), v) for k, v in e.payload.items() if k not in ("lead_ref", "conversation_ref")] + [_row("Operation", e.operation)]
        if conv and conv.get("last_text"):
            ch.append(_row("What they wrote", conv["last_text"]))
        b = card.get("binding", {})
        ch.append(_row("Connection", f"{b.get('provider')} via {b.get('mode')} ({b.get('environment')}), held by {b.get('holder_kind')}") if b.get("known") else _row("Connection", "unknown"))
        if is_msg:
            cost = card.get("cost", {})
            ch += [_row("Estimated cost", (f"{cost.get('estimate_minor', 0)} minor units {cost.get('currency', '')}, metered by {cost.get('metered_by')} ({cost.get('source')})"
                                           + ("" if cost.get("estimate_known") else "; the price is not known"))),
                   _row("Provider window", ("inside the %sh window" % card["window"].get("window_hours")) if card.get("window", {}).get("in_window") else
                        ("outside the %sh window: only an approved template may go" % card["window"].get("window_hours") if card.get("window", {}).get("applies") else "no window rule on this channel")),
                   _row("Template", (card.get("template") or {}).get("status")),
                   _row("Consent", f"{card.get('consent', {}).get('status')} for {e.purpose} on {e.channel}" + (f" ({card['consent'].get('reason')})" if card.get("consent", {}).get("reason") else "")),
                   _row("Provider rules", "allowed" if card.get("provider_policy", {}).get("allowed") else f"refused: {card.get('provider_policy', {}).get('code')}"),
                   _row("A standing permission", "would cover this" if (card.get("standing_authorization") or {}).get("covered") else "does not cover this: you decide each time")]
        if plan:
            prop = plan["proposal"] or {}
            ch.append(_row("Written by", (prop.get("label") or "")))
            prov = (prop.get("context") or {}).get("provenance") or {}
            ch.append(_row("Why it reads this way", "; ".join(f"your entry {x.get('key')} = {x.get('value') if not isinstance(x.get('value'), (dict, list)) else json.dumps(x.get('value'), sort_keys=True)}"
                                                                 for x in prov.get("entries", [])) or "no entries of yours applied; the fixed template"))
            if prop.get("notes"):
                ch.append(_row("Notes", "; ".join(prop["notes"])))
        if card.get("blocking"):
            ch.append(_row("Cannot be sent as it stands", ", ".join(card["blocking"])))
        c.changes = [x for x in ch if x[1]]
        if is_msg and card:
            tc = typed_card(card, e, plan and {"proposal": {"send_not_before_iso": None}})
            tc["conversation"] = {"ref": e.payload.get("conversation_ref"), "channel": e.channel, "last_customer_message": (conv or {}).get("last_text") or None}
            tc["draft"] = {"kind": (plan or {}).get("draft", {}).get("kind"), "provenance": ((plan or {}).get("proposal") or {}).get("provenance_class") or "deterministic",
                           "label": ((plan or {}).get("proposal") or {}).get("label"), "context_entries": [x.get("entry_id") for x in
                                                                                                        ((((plan or {}).get("proposal") or {}).get("context") or {}).get("provenance") or {}).get("entries", [])]}
            c.typed = tc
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
        plan = s.w2.plan_by_effect(t, record_id)
        if decision == "reject":
            if plan:
                s.sidekick.reject(record_id, person=who)
            else:
                s.boundary.reject(t, record_id, approver=who)
        elif plan:
            s.sidekick.apply(record_id, person=who)
        else:
            s.boundary.approve(t, record_id, approver=who)
        s.work()


# ═══ mounting ═════════════════════════════════════════════════════════════════════════════════════════
def mount(app: Any, svc: W2Service, require_person: Callable[[Any], Any]) -> Dict[str, Any]:
    """Only the generic routes of the integration UI contract: W2 adds no route of its own."""
    from . import ui_api   # noqa: PLC0415
    return dict(ui_api.mount(app, ui_api.IntegrationHub(svc), require_person))


def install_from_env(app: Any, *, center: Any, context_store: Any, require_person: Callable[[Any], Any], env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Opt-in wiring (``AGENTIC_OS_W2_DIR``). Returns the route policies to merge, ``{}`` when the service is not configured."""
    env = os.environ if env is None else env
    root = (env.get(ENV_DIR) or "").strip()
    if not root or not os.path.exists(os.path.join(root, "w2.json")):
        return {}
    svc = W2Service(root, load_config(root), context_store=context_store)
    app.state.w2 = svc
    gw = getattr(app.state, "governed_writes", None)
    if gw is not None:
        gw.halted = svc.approvals.halted
    if center is not None:
        center.sources[SOURCE] = InboxApprovalSource(svc)
    try:
        svc.start(float(env.get(ENV_INTERVAL, "3") or 3))
    except ValueError:
        svc.start(3.0)
    return mount(app, svc, require_person)


def register_context(registry: Any, env: Optional[Mapping[str, str]] = None) -> bool:
    """When W2 is configured, the capabilities whose keys it reads (support hand-offs, customer messages) join the Sidekick registry, so the person can set them on the 'Your context' screens."""
    env = os.environ if env is None else env
    if not (env.get(ENV_DIR) or "").strip():
        return False
    context_keys.register_all(registry, replace=True)
    return True
