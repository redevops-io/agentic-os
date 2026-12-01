"""A W1 world: the outbound world plus the workflow, the webhook inbox, the identity graph, the person's context and Sidekick. FIXTURE-TESTED (simulators)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any, Dict, Mapping, Optional

from agentic_os.agent_gateway.contracts import GatewayPrincipal
from agentic_os.integration.durable_inbox import DurableEventInbox
from agentic_os.integration.identity_graph import SqliteIdentityStore
from agentic_os.integration.standing_authorization import StaticDirectory
from agentic_os.integration.w1 import (
    FollowupQueue, GatewayCaller, LeadDirectory, LeadWorker, SidekickFollowup, W1Config, W1Store, context_resolver,
)
from agentic_os.integration.webhook_route import handle_webhook
from agentic_os.overlays import Principal
from tests.outbound_world import GRANTS, T, Clock, World

SECRET = "".join(["w1", "-", "form", "-", "secret"])
META_SECRET = "".join(["w1", "-", "meta", "-", "secret"])


def sign(secret: str, body: bytes, header: str = "x-webhook-signature") -> Dict[str, str]:
    return {header: "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}


def lead_body(n: int, *, email: Optional[str] = None, consent: bool = True, fields: Optional[dict] = None, event_id: Optional[str] = None, name: str = "") -> bytes:
    email = email or f"lead{n}@example.invalid"
    d = {"type": "lead.created", "id": event_id or f"form-{n}",
         "fields": {"name": name or f"Pat Example{n}", "email": email, "phone": f"+1555010{n:04d}", "budget": 9000, "postcode": "", **(fields or {})},
         "utm": {"utm_source": "newsletter", "utm_campaign": "launch"},
         "consent": ({"email": ["service", "sales_followup"]} if consent else {})}
    return json.dumps(d, sort_keys=True).encode()


class W1World(World):
    def __init__(self, root: Any, clock=None, **kw: Any) -> None:
        super().__init__(root, clock, **kw)
        r = lambda n: os.path.join(self.root, n)            # noqa: E731
        self.w1 = W1Store(r("w1.db"), clock=self.clock)
        self.identity = SqliteIdentityStore(r("identity.db"))
        self.inbox = DurableEventInbox(r("inbox.db"), secrets={"generic": SECRET, "meta": META_SECRET}, clock=self.clock)
        self.standing.directory = LeadDirectory(self.w1)
        GRANTS["worker:w1"] = {"comms.send", "crm.write"}
        GRANTS["sidekick:person:owner"] = {"comms.send", "crm.write"}
        GRANTS["scheduler:w1"] = {"comms.send", "crm.write"}
        GRANTS["mission:w1"] = {"comms.send", "crm.write"}
        self.w1.set_route(T, "crm", "b-crm", actor="owner")
        self.w1.set_route(T, "messaging.email", "b-mail", actor="owner")
        self.cfg = W1Config(tenant=T)
        self.caller = GatewayCaller(self.gateway, lambda subject, tenant: GatewayPrincipal(Principal(self._subject(subject), "service", (), tenant), client_id="w1", workspace=tenant))
        self.context = None
        self.worker: Optional[LeadWorker] = None

    @staticmethod
    def _subject(s: str) -> str:
        return "worker:w1" if s.startswith("worker:") else s if s.startswith(("sidekick:", "mission:", "scheduler:")) else s

    def use_context(self, store: Any) -> None:
        self.ctx_store = store
        self.context = context_resolver(store)
        self.build_worker()

    def build_worker(self, **cfg: Any) -> LeadWorker:
        for k, v in cfg.items():
            setattr(self.cfg, k, v)
        self.worker = LeadWorker(config=self.cfg, store=self.w1, call=self.caller, identity=self.identity, consent=self.consent, context=self.context,
                                 clock=self.clock, fetch_lead=getattr(self, "fetch_lead", None))
        self.queue = FollowupQueue(self.worker)
        self.sidekick = SidekickFollowup(self.worker, self.boundary)
        return self.worker

    # ── webhook ──────────────────────────────────────────────────────────────────────────────────────
    def post(self, body: bytes, *, provider: str = "generic", secret: str = SECRET, headers: Optional[Mapping[str, str]] = None):
        h = dict(headers) if headers is not None else sign(secret, body, "x-webhook-signature" if provider == "generic" else "x-hub-signature-256")
        return handle_webhook(self.inbox, provider, "POST", {}, h, body)

    def work(self) -> Dict[str, int]:
        return self.worker.run_once(self.inbox)

    def lead_by_n(self, n: int) -> dict:
        return self.w1.lead_by_email(T, f"lead{n}@example.invalid")


def add_binding(w: W1World, bid: str, provider: str, mode, **kw) -> None:
    """A further connection (another mode or another account) with its own credential reference and simulated key."""
    from agentic_os.integration.bindings import BindingStore  # noqa: F401
    from tests.outbound_world import binding
    w.bindings.put(binding(bid, provider, mode, **kw), actor="owner")
    w.secrets.d[f"ref/{bid}"] = f"sim-key-{bid}"
    w.backend.add_credential(f"sim-key-{bid}", bid)
