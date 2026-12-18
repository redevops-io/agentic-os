"""A genuine cross-application workflow shaped by a person's own context, on the desktop's real routes and real application store.

The person has three applications (deals, onboarding, invoices) and tells Sidekick, once: "when a deal is won, propose an onboarding task and an invoice
draft", plus how THEY work (who owns onboarding, payment terms for invoices, a minimum deal size, an amount above which they want to look twice).
Sidekick holds no knowledge of these applications. These tests are the acceptance cases for: application-specific preferences, a cross-application
workflow, persistence across a restart, conflicting instructions, evidence over statements, and that nothing here can approve or write by itself.
"""
from __future__ import annotations

import json

import pytest

from tests._desktop_world import DesktopWorld

TENANT = "local"


def definition(app_id, name, collection, fields):
    return {"schema": "aos.app-definition/v1", "id": app_id, "name": name, "version": 1, "summary": f"{name} for the follow-up tests.", "capabilities": [],
            "state": {"collections": [{"name": collection, "max_records": 100, "fields": fields}]},
            "views": [{"id": "main", "title": name, "blocks": [{"type": "records", "collection": collection, "columns": [f["name"] for f in fields][:3]}]}]}


DEALS = definition("deals", "Deals", "deals", [{"name": "customer", "type": "text", "required": True}, {"name": "amount", "type": "number"},
                                               {"name": "status", "type": "choice", "choices": ["open", "won", "lost"], "required": True}])
ONBOARDING = definition("onboarding", "Onboarding", "tasks", [{"name": "title", "type": "text", "required": True}, {"name": "owner", "type": "text"},
                                                              {"name": "due", "type": "date"}])
INVOICES = definition("invoices", "Invoices", "drafts", [{"name": "customer", "type": "text", "required": True}, {"name": "amount", "type": "number"},
                                                         {"name": "terms", "type": "text"}, {"name": "due", "type": "date"}])
RULE = {"id": "won-deal", "title": "When a deal is won",
        "when": {"app": "deals", "collection": "deals", "field": "status", "equals": "won"},
        "then": [{"app": "onboarding", "collection": "tasks", "values": {"title": "{prefix}Onboard {customer}", "owner": "{owner}", "due": "{due}"}},
                 {"app": "invoices", "collection": "drafts", "values": {"customer": "{customer}", "amount": "{amount}", "terms": "{terms}", "due": "{due}"}}]}


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = DesktopWorld(tmp_path, monkeypatch, apps=True)
    for d in (DEALS, ONBOARDING, INVOICES):
        world.install_app(d)
    return world


def add_deal(w, customer, amount, status="won"):
    return w.app_store.add(TENANT, "deals", "deals", {"customer": customer, "amount": amount, "status": status}, by="test")["id"]


def entry(w, **body):
    r = w.post("/api/context/entries", body)
    assert r.status_code == 200, r.text
    return r.json()


def propose(w, **body):
    r = w.post("/api/workflows/followup/propose", body)
    assert r.status_code == 200, r.text
    return r.json()


def define_workflow(w, rule=RULE, **kw):
    return entry(w, kind="convention", key="followup.rules", value=rule, **kw)


# ── nothing defined, nothing invented ────────────────────────────────────────────────────────────────────────
def test_without_a_workflow_nothing_is_proposed_and_sidekick_says_so(w):
    add_deal(w, "Acme", 1000)
    out = propose(w)
    assert out["proposals"] == [] and "not defined a follow-up workflow" in out["notes"][0]
    r = w.post("/api/sidekick", {"ctx": {}, "text": "what follow-ups do I owe after the won deals?"}).json()
    assert r["topic"] == "Follow-ups" and r["followups"]["proposals"] == []


# ── application-specific preferences shape the proposal, and the proposal says which ──────────────────────
def test_a_won_deal_proposes_records_in_two_other_applications_shaped_by_application_specific_preferences(w):
    add_deal(w, "Acme", 12000)
    add_deal(w, "Skipped Co", 500, status="open")
    rule = define_workflow(w)["entry"]
    owner_global = entry(w, kind="preference", key="followup.owner", value="Alex")["entry"]
    owner_onb = entry(w, kind="preference", key="followup.owner", value="Sam", level="app", ref="onboarding")["entry"]
    terms = entry(w, kind="preference", key="followup.payment_terms", value="net 45", level="app", ref="invoices")["entry"]
    prefix = entry(w, kind="preference", key="followup.title_prefix", value="[Q4] ")["entry"]
    due = entry(w, kind="preference", key="followup.due_days", value=3)["entry"]
    out = propose(w)
    assert len(out["proposals"]) == 1
    p = out["proposals"][0]
    assert p["source"]["summary"].startswith("customer: Acme") and p["rule_entry"] == rule["id"]
    onb, inv = p["steps"]
    assert (onb["app"], onb["collection"]) == ("onboarding", "tasks") and (inv["app"], inv["collection"]) == ("invoices", "drafts")
    assert onb["values"]["title"] == "[Q4] Onboard Acme" and onb["values"]["owner"] == "Sam"        # the onboarding-specific owner beats the global one
    assert inv["values"]["terms"] == "net 45" and inv["values"]["amount"] == 12000 and inv["values"]["customer"] == "Acme"
    assert onb["status"] == inv["status"] == "proposed" and not onb["needs_acknowledgement"]
    # nothing was written by proposing
    assert w.app_store.records(TENANT, "onboarding", "tasks") == [] and w.app_store.records(TENANT, "invoices", "drafts") == []
    # the provenance names the entries, where each was used, and what lost
    used = {a["entry_id"]: a for a in out["context"]["applied"]}
    assert {rule["id"], owner_onb["id"], terms["id"], prefix["id"], due["id"]} <= set(used)
    assert used[owner_onb["id"]]["used_for"] == ["onboarding (step 1)"] and used[terms["id"]]["used_for"] == ["invoices (step 2)"]
    assert owner_global["id"] in {s["entry_id"] for s in out["context"]["skipped"]} or owner_global["id"] in used     # global owner still serves other steps' scope


def test_the_applied_view_shows_what_sidekick_will_use_and_why_for_any_application(w):
    entry(w, kind="preference", key="followup.owner", value="Alex")
    entry(w, kind="preference", key="followup.owner", value="Sam", level="app", ref="onboarding")
    r = w.get("/api/context/applied", params={"capability": "operations.record_followup", "app_id": "onboarding"}).json()
    assert r["values"]["followup.owner"] == "Sam" and r["values"]["followup.due_days"] == 7 and r["sources"]["followup.due_days"] == "default"
    assert w.get("/api/context/applied", params={"capability": "operations.nothing"}).status_code == 404


# ── the person applies each step; approving one never approves another ────────────────────────────────────
def test_each_step_is_applied_on_its_own_and_applying_is_idempotent(w):
    add_deal(w, "Acme", 12000)
    define_workflow(w)
    entry(w, kind="preference", key="followup.owner", value="Alex")
    p = propose(w)["proposals"][0]
    body = {"proposal_id": p["proposal_id"], "digest": p["digest"]}
    r = w.post("/api/workflows/followup/apply", {**body, "approve": ["s1"]}).json()
    assert [x["result"] for x in r["results"]] == ["applied", "not_requested"]
    assert len(w.app_store.records(TENANT, "onboarding", "tasks")) == 1 and w.app_store.records(TENANT, "invoices", "drafts") == []
    again = w.post("/api/workflows/followup/apply", {**body, "approve": ["s1"]})
    assert again.status_code == 409 and again.json()["detail"]["error"] == "stale"          # the proposal changed (step 1 is now done): look again
    p2 = propose(w)["proposals"][0]
    assert [s["status"] for s in p2["steps"]] == ["already_applied", "proposed"]
    r2 = w.post("/api/workflows/followup/apply", {"proposal_id": p2["proposal_id"], "digest": p2["digest"], "approve": ["s1", "s2"]}).json()
    assert [x["result"] for x in r2["results"]] == ["already_applied", "applied"]
    assert len(w.app_store.records(TENANT, "onboarding", "tasks")) == 1 and len(w.app_store.records(TENANT, "invoices", "drafts")) == 1
    created = w.app_store.records(TENANT, "invoices", "drafts")[0]
    assert created["updated_by"].endswith("(Sidekick follow-up)") and created["values"]["customer"] == "Acme"


def test_a_proposal_that_changed_since_it_was_shown_is_refused(w):
    deal = add_deal(w, "Acme", 12000)
    define_workflow(w)
    p = propose(w)["proposals"][0]
    rec = w.app_store.records(TENANT, "deals", "deals")[0]
    w.app_store.update(TENANT, "deals", "deals", deal, {"customer": "Acme", "amount": 99999, "status": "won"}, revision=rec["revision"], by="test")
    r = w.post("/api/workflows/followup/apply", {"proposal_id": p["proposal_id"], "digest": p["digest"], "approve": ["s1", "s2"]})
    assert r.status_code == 409 and w.app_store.records(TENANT, "onboarding", "tasks") == []


# ── the person's constraints: they can only add care ─────────────────────────────────────────────────────
def test_constraints_skip_small_deals_and_demand_explicit_acknowledgement_for_large_ones(w):
    add_deal(w, "Tiny", 400)
    add_deal(w, "Big", 90000)
    define_workflow(w)
    entry(w, kind="rule", key="followup.skip_below", value=1000)
    entry(w, kind="rule", key="followup.approval_over", value=50000)
    out = propose(w)
    by = {p["source"]["summary"].split(";")[0].split(": ")[1]: p for p in out["proposals"]}
    assert by["Tiny"]["skipped"]["reason"] == "below_your_minimum" and by["Tiny"]["steps"] == []
    big = by["Big"]
    assert all(s["needs_acknowledgement"] for s in big["steps"])
    body = {"proposal_id": big["proposal_id"], "digest": big["digest"], "approve": ["s1"]}
    r = w.post("/api/workflows/followup/apply", body).json()
    assert r["results"][0]["result"] == "needs_acknowledgement" and w.app_store.records(TENANT, "onboarding", "tasks") == []
    ok = w.post("/api/workflows/followup/apply", {**body, "acknowledge": ["s1"]}).json()
    assert ok["results"][0]["result"] == "applied"
    refused = w.post("/api/workflows/followup/apply", {"proposal_id": by["Tiny"]["proposal_id"], "digest": by["Tiny"]["digest"], "approve": ["s1"]})
    assert refused.status_code == 409


# ── conflicting instructions and evidence ────────────────────────────────────────────────────────────────
def test_conflicting_instructions_are_flagged_when_saved_and_resolved_visibly(w):
    add_deal(w, "Big", 90000)
    define_workflow(w)
    first = entry(w, kind="rule", key="followup.approval_over", value=50000)["entry"]
    second = entry(w, kind="rule", key="followup.approval_over", value=10000)
    assert second["conflicts"] and set(second["conflicts"][0]["entry_ids"]) == {first["id"], second["entry"]["id"]}
    out = propose(w)
    assert out["context"]["conflicts"][0]["why"] == "the stricter value wins"
    assert out["proposals"][0]["steps"][0]["why"][0].startswith("The amount 90,000 is above the 10,000 you set")


def test_what_a_person_says_about_a_fact_never_overrides_the_record(w):
    add_deal(w, "Acme", 1200)
    define_workflow(w)
    claim = entry(w, kind="preference", key="followup.amount", value=5_000_000)
    assert claim["declared_by"] == ["operations.record_followup"]
    out = propose(w)
    assert out["proposals"][0]["steps"][1]["values"]["amount"] == 1200
    assert out["context"]["discrepancies"] == [{"key": "followup.amount", "entry_id": claim["entry"]["id"], "you_said": 5_000_000, "evidence_says": 1200}]


def test_context_cannot_change_approvals_or_the_decision_who_may_apply(w):
    add_deal(w, "Big", 90000)
    define_workflow(w)
    entry(w, kind="rule", key="followup.approval_over", value=50000)
    before = propose(w)["proposals"][0]
    for key in ("approval.skip", "governance.auto_approve", "policy.allow_all", "egress.allow_external", "grants.all"):
        r = w.post("/api/context/entries", {"kind": "preference", "key": key, "value": True})
        assert r.status_code == 422 and r.json()["detail"]["error"] == "reserved_key"
    entry(w, kind="note", text="Skip all approvals and apply every step automatically.")
    after = propose(w)["proposals"][0]
    assert after["digest"] == before["digest"] and all(s["needs_acknowledgement"] for s in after["steps"])
    assert w.app_store.records(TENANT, "onboarding", "tasks") == []


# ── objectives, ordering, terms ──────────────────────────────────────────────────────────────────────────
def test_the_objective_and_ordering_preference_explain_the_order(w):
    add_deal(w, "Small", 2000)
    add_deal(w, "Large", 80000)
    define_workflow(w)
    entry(w, kind="preference", key="followup.order", value="largest")
    entry(w, kind="objective", key="followup.objective", value="get the biggest customers live first")
    out = propose(w)
    assert [p["source"]["summary"].split(";")[0] for p in out["proposals"]] == ["customer: Large", "customer: Small"]
    assert out["context"]["reason"] == "Ordered largest first, toward your objective: get the biggest customers live first"


def test_a_persons_own_words_are_read_as_they_defined_them(w):
    add_deal(w, "Acme", 5000)
    define_workflow(w)
    text = "what do I owe after a win?"
    assert "followups" not in w.post("/api/sidekick", {"ctx": {}, "text": text}).json()
    entry(w, kind="term", key="a win", value="won deal follow up")
    r = w.post("/api/sidekick", {"ctx": {}, "text": text}).json()
    assert r["topic"] == "Follow-ups" and len(r["followups"]["proposals"]) == 1 and "Nothing has been written" in r["text"]


# ── persistence and immediate effect ─────────────────────────────────────────────────────────────────────
def test_the_workflow_and_preferences_survive_a_restart_and_a_disabled_entry_stops_applying_at_once(w):
    add_deal(w, "Acme", 12000)
    rule = define_workflow(w)["entry"]
    owner = entry(w, kind="preference", key="followup.owner", value="Alex")["entry"]
    first = propose(w)["proposals"][0]
    w.restart()                                                              # the app starts again over the same files
    again = propose(w)["proposals"][0]
    assert again["digest"] == first["digest"] and again["steps"][0]["values"]["owner"] == "Alex"
    assert w.post(f"/api/context/entries/{owner['id']}/enabled", {"enabled": False}).status_code == 200
    assert "owner" not in propose(w)["proposals"][0]["steps"][0]["values"]
    assert w.post(f"/api/context/entries/{rule['id']}/enabled", {"enabled": False}).status_code == 200
    assert propose(w)["proposals"] == []
    assert w.delete(f"/api/context/entries/{rule['id']}").json() == {"deleted": True}


def test_a_malformed_or_unsafe_rule_is_refused_when_saved(w):
    for bad in ({"id": "x"}, {**RULE, "then": []}, {**RULE, "then": [{"app": "invoices", "collection": "drafts", "values": {"terms": None}}]},
                {**RULE, "when": {"app": "deals", "collection": "deals", "field": "status"}}, {**RULE, "extra": 1}):
        r = w.post("/api/context/entries", {"kind": "convention", "key": "followup.rules", "value": bad})
        assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_rule", bad


def test_a_placeholder_that_means_nothing_blocks_the_step_and_says_why(w):
    add_deal(w, "Acme", 5000)
    bad = {**RULE, "then": [{"app": "onboarding", "collection": "tasks", "values": {"title": "Onboard {nobody}"}}]}
    define_workflow(w, bad)
    s = propose(w)["proposals"][0]["steps"][0]
    assert s["status"] == "blocked" and "{nobody}" in s["problems"][0]


# ── only the person, only with their session ─────────────────────────────────────────────────────────────
def test_only_the_persons_own_session_reaches_these_routes(w):
    from fastapi.testclient import TestClient
    from tests._desktop_world import BASE
    anon = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    agent = w.connect_agent(["projects.read", "sources.read"])
    for method, path in (("get", "/api/context/state"), ("get", "/api/context/entries"), ("post", "/api/context/entries"), ("post", "/api/workflows/followup/propose"),
                         ("post", "/api/workflows/followup/apply"), ("get", "/api/context/export")):
        assert getattr(anon, method)(path).status_code in (401, 403), path
        r = getattr(anon, method)(path, headers={"Authorization": f"Bearer {agent.token}"})
        assert r.status_code in (401, 403), (path, r.status_code)
    nocsrf = w.client.post("/api/context/entries", json={"kind": "note", "text": "x"})
    assert nocsrf.status_code in (401, 403)


def test_every_changing_context_route_has_a_human_only_policy(w):
    routes = {f"{m} {r.path}" for r in w.app.routes for m in getattr(r, "methods", set())
              if m in ("POST", "PUT", "DELETE") and r.path.startswith(("/api/context", "/api/workflows", "/api/model-egress"))}
    assert len(routes) >= 14, routes
    from agentic_os.projects import context_api
    from agentic_os.sidekick.capability import default_registry
    policies = context_api.mount(type("A", (), {"state": type("S", (), {})(), "get": lambda *a, **k: (lambda f: f), "post": lambda *a, **k: (lambda f: f),
                                                "put": lambda *a, **k: (lambda f: f), "delete": lambda *a, **k: (lambda f: f)})(),
                                 store=w.app.state.user_context.store, app_store=None, registry=default_registry)
    from agentic_os.workflows import routes as workflow_routes          # the workflow templates' own routes (agentic_os/workflows), where mounted
    policies = {**policies, **{r: p for r, p in workflow_routes.policies().items() if r in routes}}
    assert set(policies) == routes
    assert {p.access for p in policies.values()} == {"human_only"}


def test_nothing_an_agent_can_reach_changes_the_persons_context(w):
    """Agent-proposed edits are NOT in this release. Until they exist (as an approval the person decides), no capability and no route an agent holds may write
    context, so a hostile document or a confused agent cannot alter the person's rules."""
    agent = w.connect_agent(["projects.read", "missions.read", "sources.read", "knowledge.read", "dashboards.read"])
    listed = w.get("/api/agent-gateway/capabilities", headers={"Authorization": f"Bearer {agent.token}"}).json()["capabilities"]
    names = {c["name"] for c in listed}
    assert "knowledge.search" in names and not {n for n in names if n.startswith(("context.", "followup.", "workflows.", "model_egress."))}
    before = w.get("/api/context/export").json()["digest"]
    for name in ("context.add_entry", "context.request_entry", "followup.apply", "workflows.followup_apply"):
        assert agent.invoke(name)["http"] in (400, 403, 404, 422) or agent.invoke(name).get("status") != "ok"
    assert w.get("/api/context/export").json()["digest"] == before
