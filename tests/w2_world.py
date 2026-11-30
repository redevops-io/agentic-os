"""A W2 world: the outbound world plus a Chatwoot simulator behind the real adapter (over httpx.MockTransport), the webhook inbox, the identity store, the person's context,
the conversation rules on the guard, and the worker with its three other entry points. FIXTURE-TESTED (simulators): nothing here reaches a network.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Mapping, Optional

import httpx

from agentic_os.agent_gateway.contracts import GatewayPrincipal
from agentic_os.integration.chatwoot_adapter import ChatwootAdapter
from agentic_os.integration.chatwoot_sim import ChatwootSim, handle_http, sign_delivery
from agentic_os.integration.durable_inbox import DurableEventInbox
from agentic_os.integration.identity_graph import SqliteIdentityStore
from agentic_os.integration.w1 import GatewayCaller
from agentic_os.integration.w1_service import _EmptyResolution
from agentic_os.integration.w2 import ConversationDirectory, ConversationRules, ConversationStore, InboxWorker, ReplyQueue, SidekickReply, W2Config
from agentic_os.integration.webhook_route import handle_webhook
from agentic_os.overlays import Principal
from tests.outbound_world import GRANTS, T, Clock, World

SECRET = "".join(["w2", "-", "chatwoot", "-", "secret"])
TOKEN = "cw-test-token"


def _transport(sim: ChatwootSim) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        status, out = handle_http(sim, req.method, str(req.url.raw_path.decode()), dict(req.headers), req.content)
        return httpx.Response(status, json=out)
    return httpx.MockTransport(handler)


class W2World(World):
    def __init__(self, root: Any, clock=None, *, echo_returns: str = "both", echo_verified: bool = True, **kw: Any) -> None:
        super().__init__(root, clock, **kw)
        r = lambda n: os.path.join(self.root, n)            # noqa: E731
        self.sim = ChatwootSim(r("chatwoot.db"), clock=self.clock, echo_returns=echo_returns)
        self.sim.add_token(TOKEN)
        self.secrets.d["ref/b-inbox"] = TOKEN
        self.owners = {"maria": 12}
        self.adapters["chatwoot"] = lambda b, cred: ChatwootAdapter(self.mint, base_url="http://chatwoot.invalid", credential=cred, transport=_transport(self.sim),
                                                                    echo_verified=echo_verified, owners=self.owners)
        self.boundary.adapters = self.adapters
        self.w2 = ConversationStore(r("w2.db"), clock=self.clock)
        self.identity = SqliteIdentityStore(r("identity.db"))
        self.inbox = DurableEventInbox(r("inbox.db"), secrets={"chatwoot": SECRET}, clock=self.clock)
        self.rules = ConversationRules(self.w2)
        self.guard.rules = (self.rules,)
        self.guard.inbound_oracle = self.rules.oracle
        self.standing.directory = ConversationDirectory(self.w2)
        for s in ("worker:w2", "scheduler:w2", "mission:w2", "sidekick:person:owner"):
            GRANTS[s] = {"comms.send", "support.write"}
        self.w2.set_route(T, "chat.inbox", "b-inbox", actor="owner")
        self.cfg = W2Config(tenant=T, owners=self.owners)
        self.caller = GatewayCaller(self.gateway, lambda subject, tenant: GatewayPrincipal(Principal(subject, "service", (), tenant), client_id="w2", workspace=tenant))
        self.context = lambda cap, facts=None: _EmptyResolution(cap)
        self.env = {"b-inbox": "sandbox"}
        self.drafter = None
        self.build_worker()

    def build_worker(self, **cfg: Any) -> InboxWorker:
        for k, v in cfg.items():
            setattr(self.cfg, k, v)
        self.worker = InboxWorker(config=self.cfg, store=self.w2, call=self.caller, identity=self.identity, consent=self.consent, context=self.context, clock=self.clock,
                                  drafter=self.drafter, approvals=self.boundary, environment_of=lambda b: self.env.get(b, "sandbox"))
        self.queue = ReplyQueue(self.worker)
        self.sidekick = SidekickReply(self.worker, self.boundary)
        return self.worker

    def use_context(self, store: Any) -> None:
        from agentic_os.integration.w1 import context_resolver
        self.context = context_resolver(store)
        self.build_worker()

    # ── the inbox ────────────────────────────────────────────────────────────────────────────────────
    def conversation(self, channel: str = "whatsapp", n: int = 1, **kw: Any) -> int:
        who = dict(name=f"Pat Example{n}", email=f"pat{n}@example.invalid" if channel in ("email", "web") else "", phone=f"+1555010{n:04d}" if channel in ("whatsapp", "sms") else "",
                   source_id={"whatsapp": f"1555010{n:04d}", "email": f"pat{n}@example.invalid", "messenger": f"psid-{n}", "instagram": f"igsid-{n}", "telegram": f"{4000 + n}"}.get(channel, f"s-{n}"))
        who.update(kw)
        return self.sim.open_conversation(channel=channel, **who)

    def deliver(self, event: Mapping[str, Any], *, secret: str = SECRET, ts: Optional[int] = None, delivery_id: str = "", headers: Optional[Mapping[str, str]] = None):
        """POST one delivery to the REAL webhook route over the durable inbox, signed with Chatwoot's documented scheme."""
        body = json.dumps(event, sort_keys=True).encode()
        h = dict(headers) if headers is not None else sign_delivery(secret, body, ts=int(self.clock.t) if ts is None else ts, delivery_id=delivery_id)
        return handle_webhook(self.inbox, "chatwoot", "POST", {}, h, body)

    def customer_says(self, cid: int, text: str, **kw: Any):
        ev = self.sim.inbound(cid, text, **kw)
        return self.deliver(ev, delivery_id=f"dlv-m{ev['id']}"), ev

    def work(self) -> Dict[str, int]:
        """What the service does in one pass: drain the inbox, then give every plan that waits for something a turn (an approval may have landed)."""
        stats = self.worker.run_once(self.inbox)
        for pl in self.w2.plans(T):
            if pl["state"] in ("new", "note_awaiting_approval", "note_unknown", "assign_awaiting_approval", "drafted", "awaiting_approval"):
                self.worker.advance_plan(pl["id"], protocol="webhook")
        return stats

    def ref(self, cid: int) -> str:
        return f"1/{cid}"

    def plans(self, cid: Optional[int] = None, **kw: Any):
        return self.w2.plans(T, ref=self.ref(cid) if cid else "", **kw)

    def kinds(self, cid: int):
        return [e["kind"] for e in self.w2.timeline(T, self.ref(cid))]

    def approve_all(self, by: str = "person:owner") -> int:
        n = 0
        for p in self.boundary.approvals.pending(T):
            self.boundary.approve(T, p["effect_id"], approver=by)
            n += 1
        return n

    def note_grant(self, grant_id: str = "g-notes", binding_id: str = "b-inbox") -> str:
        from runtime_contracts.integration import StandingGrantTerms
        b = self.bindings.get(T, binding_id)
        self.bindings.grant(StandingGrantTerms(grant_id=grant_id, tenant=T, binding_id=binding_id, binding_fingerprint=b.authority_fingerprint(),
                                               operations=("support.note.create", "support.conversation.assign"), spend_limit_minor=0, currency="USD",
                                               expires_at="2027-03-01T00:00:00Z", granted_by="owner", max_calls=100), actor="owner")
        self.cfg.note_grant_id = grant_id
        self.cfg.assign_grant_id = grant_id
        return grant_id

    def support_policy(self, pid: str = "p-support", **kw: Any):
        base = dict(channel="whatsapp", recipient_selector="support_contacts", message_classes=("acknowledgement", "missing_info_request", "appointment_confirmation"),
                    operations=("chat.message.send",), binding_id="b-inbox", max_calls=50, spend_limit_minor=100, currency="USD")
        base.update(kw)
        p = self.standing_policy(pid, **base)
        self.cfg.standing_policy_id = pid
        return p


def known_conversation(w: "W2World", channel: str = "telegram", n: int = 1, text: str = "hello", *, consent: bool = True) -> int:
    """A conversation a verified delivery created, without running the workflow on it: the sim's event is parsed and recorded as the worker would, so a test can drive the BOUNDARY
    from any entry point on exactly the same state."""
    from types import SimpleNamespace
    from agentic_os.integration.w2 import contact_points, parse_event, subject_of
    cid = w.conversation(channel, n)
    ev = w.sim.inbound(cid, text, at=w.clock.t - 60)
    _, m = parse_event(SimpleNamespace(body=json.dumps(ev).encode(), event_id=f"dlv-{ev['id']}"), tenant=T)
    pts, _ = contact_points(channel, email=m.email, phone=m.phone, source_id=m.source_id, identifier=m.identifier)
    w.w2.add_message(m)
    w.w2.upsert_conversation(m, binding_id="b-inbox", subject=subject_of(pts, channel), points=[p.key for p in pts])
    if consent:
        w.consent.grant(T, subject_of(pts, channel), channel, "support", source="inbound_message", evidence_ref=f"chatwoot:{m.ref}:{m.message_id}", captured_via="b-inbox")
    return cid


def reply_for(w: "W2World", cid: int, key: str, **kw: Any) -> Dict[str, Any]:
    c = w.w2.conversation(T, f"1/{cid}")
    a = dict(binding_id="b-inbox", conversation_ref=c["ref"], subject=c["subject"], channel=c["channel"], purpose="support", message_class="acknowledgement",
             body="Thank you, we have your message.", idempotency_key=key, cost_minor=0)
    a.update(kw)
    return a
