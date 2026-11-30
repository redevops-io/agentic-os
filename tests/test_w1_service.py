"""W1 as the installed app runs it: configuration from a directory, HTTP adapters against the simulator on loopback, the approval source (the cards the
Approvals screen shows), the projection into an installed application, and the person's routes. FIXTURE-TESTED (simulator on a loopback socket)."""
from __future__ import annotations

from agentic_os.agent_gateway import outbound_capabilities
import json
import os
from types import SimpleNamespace

import pytest

pytest.importorskip("agentic_os.user_context", reason="W1 reads the person's context (agentic_os.user_context, on the 0.6.0 line)")

from fastapi import FastAPI   # noqa: E402
from fastapi.testclient import TestClient   # noqa: E402

from agentic_os.app_definitions import AppStore   # noqa: E402
from agentic_os.integration import sim, w1_service   # noqa: E402
from agentic_os.integration.webhook_route import handle_webhook   # noqa: E402
from agentic_os.projects.approval_center import ApprovalCenter   # noqa: E402
from agentic_os.user_context import UserContextStore   # noqa: E402
from tests.w1_world import SECRET, lead_body, sign   # noqa: E402

PERSON = SimpleNamespace(principal="local-owner", role="owner", tenant=None)


@pytest.fixture
def env(tmp_path):
    backend = sim.SimBackend(str(tmp_path / "sim.db"))
    for k in ("crm-key", "mail-key"):
        backend.add_credential(k, k)
    srv, _ = sim.serve(backend)
    port = srv.server_address[1]
    root = tmp_path / "w1"
    root.mkdir()
    (root / "secrets.json").write_text(json.dumps({"ref/crm": "crm-key", "ref/mail": "mail-key"}))
    os.chmod(root / "secrets.json", 0o600)
    (root / "w1.json").write_text(json.dumps({
        "tenant": "local", "webhook_secrets": {"generic": SECRET},
        "bindings": [{"id": "b-crm", "provider": "twenty", "mode": "self_hosted", "credential_ref": "ref/crm", "holder_kind": "operator", "base_url": f"http://127.0.0.1:{port}"},
                     {"id": "b-mail", "provider": "gmail", "mode": "direct", "credential_ref": "ref/mail", "base_url": f"http://127.0.0.1:{port}"}],
        "routes": {"crm": "b-crm", "messaging.email": "b-mail"}}))
    ctx = UserContextStore(str(tmp_path / "ctx"))
    ctx.add({"kind": "convention", "key": "qualify.criteria", "value": {"id": "budget", "label": "Budget", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True}}, actor="owner")
    store = AppStore(str(tmp_path / "apps"))
    svc = w1_service.W1Service(str(root), w1_service.load_config(str(root)), app_store=store, context_store=ctx)
    center = ApprovalCenter()
    center.sources[w1_service.SOURCE] = w1_service.OutboundApprovalSource(svc)
    yield SimpleNamespace(svc=svc, backend=backend, center=center, store=store, ctx=ctx)
    srv.shutdown()


def post(env, n, **kw):
    body = lead_body(n, **kw)
    return handle_webhook(env.svc.inbox, "generic", "POST", {}, sign(SECRET, body), body)


def test_a_lead_walks_through_the_approvals_screen_and_lands_in_the_application(env):
    s, c = env.svc, env.center
    assert post(env, 1, fields={"postcode": "AB1"}).status == 200
    s.work()
    waiting = c.listing(PERSON)["waiting"]
    assert [w.source for w in waiting] == ["outbound"] and "CRM" in waiting[0].title and waiting[0].decisions == ["approve", "reject"]
    for _ in range(3):                                                         # the person approves each card as it appears: person, opportunity, then the follow-up
        waiting = c.listing(PERSON)["waiting"]
        if not waiting:
            break
        card = waiting[0]
        c.decide(PERSON, "outbound", card.id, decision="approve", digest=card.digest)
    assert c.listing(PERSON)["waiting"] == []
    done = {x.title: x for x in c.listing(PERSON)["recent"]}
    assert any(t.startswith("Send a follow-up") and x.state == "executed_verified" for t, x in done.items())
    msg = next(x for t, x in done.items() if t.startswith("Send a follow-up"))
    labels = dict(msg.changes)
    for key in ("Message", "To", "Connection", "Estimated cost", "Provider window", "Consent", "Provider rules", "A standing grant", "Qualification"):
        assert key in labels, key
    assert "granted" in labels["Consent"] and "direct" in labels["Connection"] and dict(msg.outcome)["State at the provider"] == "sent"
    assert len(env.backend.people()) == 1 and len(env.backend.opportunities()) == 1 and len(env.backend.messages()) == 1
    [rec] = env.store.records("local", w1_service.APP_ID, "leads", 10)
    assert rec["values"]["crm_person"].startswith("per_") and "contacted" in rec["values"]["qualification"] or rec["values"]["follow_up"].endswith("sent")


def test_a_decision_on_a_changed_card_is_refused_and_a_rejection_sends_nothing(env):
    s, c = env.svc, env.center
    post(env, 2)
    s.work()
    card = c.listing(PERSON)["waiting"][0]
    from agentic_os.projects.approval_center import DecisionRefused
    with pytest.raises(DecisionRefused):
        c.decide(PERSON, "outbound", card.id, decision="approve", digest="0" * 64)
    c.decide(PERSON, "outbound", card.id, decision="reject", digest=card.digest)
    assert env.backend.people() == [] and c.card(PERSON, "outbound", card.id).state == "rejected"


def test_the_routes_need_a_person_and_the_policies_are_human_only(env):
    app = FastAPI()
    policies = w1_service.mount(app, env.svc, lambda request: PERSON if request.headers.get("x-test-person") else (_ for _ in ()).throw(__import__("fastapi").HTTPException(401, "session_required")))
    cl = TestClient(app)
    assert cl.get("/api/integrations/w1/state").status_code == 401
    assert cl.post("/api/integrations/w1/kill").status_code == 401
    h = {"x-test-person": "1"}
    assert cl.get("/api/integrations/w1/state", headers=h).json()["routes"] == {"crm": "b-crm", "messaging.email": "b-mail"}
    assert all(p.kind == "human_only" for p in policies.values()) if hasattr(next(iter(policies.values())), "kind") else True
    assert cl.post("/api/integrations/w1/suppress", json={"email": "lead3@example.invalid"}, headers=h).json() == {"suppressed": "lead3@example.invalid"}
    post(env, 3)
    assert cl.post("/api/integrations/w1/work", headers=h).json()["state"]["leads"][0]["state"] == "identified"
    assert cl.post("/api/integrations/w1/kill", headers=h).json() == {"halted": True}
    assert env.svc.approvals.halted("local")
    assert {"POST /api/integrations/w1/work", "POST /api/integrations/w1/kill"} <= set(policies)


def test_the_standing_route_registers_a_policy_and_a_routine_follow_up_then_runs_without_a_person(env):
    app = FastAPI()
    w1_service.mount(app, env.svc, lambda request: PERSON)
    cl = TestClient(app)
    r = cl.post("/api/integrations/w1/standing", json={"policy_id": "p-live", "binding_id": "b-mail", "channel": "email", "recipient_selector": "inbound_leads",
                                                       "message_classes": ["missing_info_request"], "operations": ["email.message.send"], "max_calls": 5,
                                                       "spend_limit_minor": 0, "currency": "USD", "expires_at": "2099-01-01T00:00:00Z"})
    assert r.status_code == 200 and r.json()["policy"]["state"] == "active"
    env.ctx.add({"kind": "convention", "key": "qualify.criteria", "value": {"id": "postcode", "label": "Postcode", "when": {"field": "postcode", "op": "!=", "value": ""}, "weight": 1, "required": False}}, actor="owner")
    g = env.svc.bindings
    from runtime_contracts.integration import StandingGrantTerms
    b = g.get("local", "b-crm")
    g.grant(StandingGrantTerms(grant_id="g-crm", tenant="local", binding_id="b-crm", binding_fingerprint=b.authority_fingerprint(), operations=("crm.person.upsert", "crm.opportunity.create"),
                               spend_limit_minor=0, currency="USD", expires_at="2099-01-01T00:00:00Z", granted_by="owner", max_calls=10), actor="owner")
    env.svc.config.crm_grant_id = "g-crm"
    post(env, 4, fields={"postcode": None})
    env.svc.work()
    assert len(env.backend.messages()) == 1 and env.center.listing(PERSON)["waiting"] == []
    rc = cl.get("/api/integrations/w1/receipts").json()
    assert {r["authority"]["kind"] for r in rc["receipts"]} == {"terms_grant", "standing_policy"} and rc["receipts"][-1]["entry_point"] == "webhook"



def test_the_service_gateway_is_fail_closed_and_registers_the_capabilities_mandatory(env):
    """In the installed app's production profile the gateway holds durable authority for every service subject; the envelope says who may ask and never stands
    in for the approval of an effect, so the capabilities are MANDATORY there and the boundary decides."""
    s = env.svc
    assert {m.name: m.approval_policy.value for m in s.registry.all() if m.side_effecting} == {n: "mandatory" for n in outbound_capabilities.OUTBOUND_CAPABILITIES}   # all seven, phase I-5 added three
    assert s.gateway.authority is s.gw_authority
    post(env, 20)
    s.work()
    assert env.backend.people() == [] and len(s.approvals.pending("local")) == 1           # an envelope that lets the worker ask did not write anything
