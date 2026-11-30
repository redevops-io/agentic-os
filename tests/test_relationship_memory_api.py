"""Relationship memory on the desktop's real routes: opt-in, recorders wired to the follow-up and to Your context, human-only, revocation, agents, egress.

These are also the acceptance checks a later screen must satisfy (docs/USER_RELATIONSHIP_MEMORY.md, "Acceptance checks for the screen").
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from tests._desktop_world import BASE, DesktopWorld
from tests._relmem_helpers import needs_graph
from tests.test_user_context_followup import DEALS, INVOICES, ONBOARDING, RULE, add_deal, define_workflow, entry as ctx_entry, propose

pytestmark = needs_graph
M = "/api/memory/relations"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = DesktopWorld(tmp_path, monkeypatch, apps=True)
    for d in (DEALS, ONBOARDING, INVOICES):
        world.install_app(d)
    return world


def turn_on(w, cat, **kw):
    r = w.post(f"{M}/categories/{cat}/enabled", {"enabled": True, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def items(w, cat, **params):
    r = w.get(f"{M}/{cat}/items", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def apply_first_step(w):
    p = propose(w)["proposals"][0]
    r = w.post("/api/workflows/followup/apply", {"proposal_id": p["proposal_id"], "digest": p["digest"], "approve": ["s1"]})
    assert r.status_code == 200, r.text
    return p, r.json()


# ── off by default ─────────────────────────────────────────────────────────────────────────────────────────
def test_the_state_is_off_by_default_and_saving_context_records_nothing(w):
    st = w.get(f"{M}/state").json()
    assert st["available"] and st["default"] == "off" and not any(c["enabled"] for c in st["categories"]) and st["leaves_this_computer"] is False
    assert "not encrypted" in st["storage_note"] and st["guarantees"] and st["not_guaranteed"]
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    assert not (w.context_dir / "relationships").exists()                           # nothing created, nothing recorded
    assert w.get(f"{M}/preferences/items").status_code == 409 and w.get(f"{M}/preferences/items").json()["detail"]["error"] == "category_off"
    assert w.get(f"{M}/bogus/items").status_code == 422


# ── recorders: Your context, the follow-up apply ───────────────────────────────────────────────────────────
def test_a_preference_saved_while_a_category_is_on_is_recorded_with_provenance_and_can_be_explained(w):
    turn_on(w, "preferences", retention_days=60)
    e = ctx_entry(w, kind="preference", key="followup.owner", value="Sam", level="app", ref="onboarding")["entry"]
    got = items(w, "preferences")
    assert got["total"] == 2 and got["retention_days"] == 60 and got["semantic_verification"] == "not_claimed"
    row = next(i for i in got["items"] if i["relation_type"] == "x-agentic-os.preferred_for")
    assert row["provenance"]["source_id"] == f"user-context:local/{e['id']}" and row["dst"] == "app/onboarding" and row["expires_at"] > row["recorded_at"]
    why = w.get(f"{M}/preferences/items/{row['id']}").json()
    assert why["complete"] is True and why["exact"] is True and why["coverage"][0]["status"] == "complete" and "says nothing about whether" in why["statement"]
    w.put(f"/api/context/entries/{e['id']}", {"value": "Kim", "version": e["version"]})                       # a correction is a new version: both stay, dated
    assert {i["provenance"]["source_version"] for i in items(w, "preferences")["items"]} == {"1", "2"}
    w.post(f"/api/context/entries/{e['id']}/enabled", {"enabled": False})
    assert items(w, "preferences")["total"] == 4                                    # switching an entry off records nothing and removes nothing
    ctx_entry(w, kind="note", text="free text is never recorded")
    assert items(w, "preferences")["total"] == 4


def test_applying_a_followup_step_records_workflow_history_and_proposals_cite_it_afterwards(w):
    add_deal(w, "Acme", 12000)
    define_workflow(w)
    owner = ctx_entry(w, kind="preference", key="followup.owner", value="Sam")["entry"]
    turn_on(w, "workflow_history")
    turn_on(w, "preferences")
    ctx_entry(w, kind="preference", key="followup.payment_terms", value="net 45")
    first = propose(w)
    assert [f["kind"] for f in first["memory"]["factors"]] == ["preference"]                  # on, but nothing applied yet: only the choice recorded since it was turned on is cited
    p, applied = apply_first_step(w)
    assert applied["results"][0]["result"] == "applied"
    hist = items(w, "workflow_history")
    assert hist["total"] == 2 and {i["relation_type"] for i in hist["items"]} == {"x-agentic-os.followed_up", "x-agentic-os.applied_after"}
    row = next(i for i in hist["items"] if i["relation_type"] == "x-agentic-os.applied_after")
    assert row["provenance"]["locator"] == f"proposal:{p['proposal_id']}#s1" and row["dst"].startswith("record/deals/deals/")
    p2 = propose(w)["proposals"][0]
    again = w.post("/api/workflows/followup/apply", {"proposal_id": p2["proposal_id"], "digest": p2["digest"], "approve": ["s1"]}).json()
    assert again["results"][0]["result"] == "already_applied" and items(w, "workflow_history")["total"] == 2         # idempotent: nothing recorded twice
    after = propose(w)
    texts = [f["text"] for f in after["memory"]["factors"]]
    assert any(t.startswith("Shaped by your past choices: you applied this workflow 1 time before") for t in texts), texts
    assert any('followup.payment_terms = "net 45"' in t and t.startswith("Shaped by your past choice") for t in texts)
    assert not any(owner["id"] in json.dumps(f) for f in after["memory"]["factors"])                  # the owner entry was saved BEFORE the category was on: never recorded, never cited
    assert after["memory"]["semantic_verification"] == "not_claimed" and all("provenance" in f and "complete" in f for f in after["memory"]["factors"])


def test_a_followup_without_memory_on_has_no_memory_key_and_is_unchanged(w):
    add_deal(w, "Acme", 12000)
    define_workflow(w)
    assert "memory" not in propose(w)
    apply_first_step(w)
    assert not (w.context_dir / "relationships").exists()


def test_a_proposal_digest_never_depends_on_memory(w):
    add_deal(w, "Acme", 12000)
    define_workflow(w)
    before = propose(w)["proposals"][0]["digest"]
    turn_on(w, "workflow_history")
    assert propose(w)["proposals"][0]["digest"] == before


# ── inspect, search, query ─────────────────────────────────────────────────────────────────────────────────
def test_list_filters_search_and_a_bounded_query_with_completeness(w):
    turn_on(w, "preferences")
    for i in range(3):
        ctx_entry(w, kind="preference", key=f"followup.owner" if i == 0 else f"followup.k{i}", value=f"v{i}")
    assert items(w, "preferences", relation_type="x-agentic-os.preferred_for")["total"] == 3
    assert items(w, "preferences", q="followup.k1")["total"] == 2
    assert items(w, "preferences", limit=2)["shown"] == 2 and items(w, "preferences", limit=2, offset=2)["shown"] == 2
    assert w.get(f"{M}/preferences/items", params={"relation_type": "x-agentic-os.made_up"}).status_code == 422
    q = w.post(f"{M}/query", {"category": "preferences", "seeds": ["everywhere"], "direction": "in", "relation_types": ["x-agentic-os.preferred_for"], "max_depth": 1, "max_nodes": 2}).json()
    r = q["results"]["preferences"]
    assert r["truncated"] and r["exact"] is False and q["exact"] is False and q["complete"] is False and r["semantic_verification"] == "not_claimed" and "Cut short" in r["statement"]
    ok = w.post(f"{M}/query", {"seeds": ["everywhere"], "direction": "in", "relation_types": ["x-agentic-os.preferred_for"], "max_depth": 1}).json()
    assert ok["complete"] is True and ok["categories_asked"] == ["preferences"]
    assert w.post(f"{M}/query", {"seeds": ["a"], "surprise": 1}).status_code == 422
    assert w.post(f"{M}/query", {"seeds": []}).status_code == 422


# ── delete, retention, data use ────────────────────────────────────────────────────────────────────────────
def test_delete_by_item_source_range_and_everything_with_a_verified_remnants_check(w):
    turn_on(w, "preferences")
    a = ctx_entry(w, kind="preference", key="followup.owner", value="Sam")["entry"]
    ctx_entry(w, kind="preference", key="followup.title_prefix", value="Urgent: ")
    rows = items(w, "preferences")["items"]
    one = w.post(f"{M}/preferences/delete", {"edge_id": rows[0]["id"]}).json()
    assert one["edges_removed"] == 1 and one["verified"] is True and one["remnants"] == [] and items(w, "preferences")["total"] == 3
    by_source = w.post(f"{M}/preferences/delete", {"source_id": f"user-context:local/{a['id']}"}).json()
    assert by_source["selector"] == "source" and by_source["verified"] is True and items(w, "preferences")["total"] == 1
    rng = w.post(f"{M}/preferences/delete", {"recorded_from": "2000-01-01T00:00:00Z", "recorded_to": "2999-01-01T00:00:00Z"}).json()
    assert rng["selector"] == "range" and rng["edges_removed"] == 1 and items(w, "preferences")["total"] == 0
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    assert w.post(f"{M}/preferences/delete", {"everything": True}).status_code == 422                 # typed confirmation needed
    assert w.post(f"{M}/preferences/delete", {"everything": True, "confirm": "yes"}).status_code == 422
    done = w.post(f"{M}/preferences/delete", {"everything": True, "confirm": "delete my preferences memory"}).json()
    assert done["verified"] is True and done["remnants"] == [] and items(w, "preferences")["total"] == 0
    assert w.post(f"{M}/preferences/delete", {}).status_code == 422 and w.post(f"{M}/preferences/delete", {"edge_id": "a", "source_id": "b"}).status_code == 422


def test_retention_per_category_and_the_data_use_flags(w):
    turn_on(w, "preferences", retention_days=30)
    turn_on(w, "decisions")
    assert w.post(f"{M}/categories/preferences/retention", {"retention_days": 7}).json()["retention_days"] == 7
    assert w.post(f"{M}/categories/preferences/retention", {"retention_days": 0}).status_code == 422
    cats = {c["category"]: c for c in w.get(f"{M}/state").json()["categories"]}
    assert cats["preferences"]["retention_days"] == 7 and cats["decisions"]["retention_days"] == 365
    assert cats["preferences"]["data_use"] == {"learning": "excluded", "restricted_sources": "excluded"}
    assert w.post(f"{M}/categories/preferences/data-use", {"learning": "allowed"}).json()["learning"] == "allowed"
    assert w.post(f"{M}/categories/preferences/data-use", {"learning": "sure"}).status_code == 422


def test_turning_a_category_off_deletes_it_and_needs_confirmation_when_it_holds_something(w):
    turn_on(w, "preferences")
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    refused = w.post(f"{M}/categories/preferences/enabled", {"enabled": False})
    assert refused.status_code == 422 and refused.json()["detail"]["error"] == "confirmation_required" and items(w, "preferences")["total"] == 2
    off = w.post(f"{M}/categories/preferences/enabled", {"enabled": False, "confirm_delete": True}).json()
    assert off["enabled"] is False and off["edges_removed"] == 2 and off["verified"] is True and off["remnants"] == []
    assert w.get(f"{M}/preferences/items").status_code == 409
    ctx_entry(w, kind="preference", key="followup.title_prefix", value="x")
    assert not any((w.context_dir / "relationships" / "graphs").glob("*.graph.sqlite"))              # off means off: nothing recorded again


def test_remove_everything_in_your_context_removes_the_relationship_memory_too_verified(w):
    turn_on(w, "preferences")
    turn_on(w, "workflow_history")
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    add_deal(w, "Acme", 12000)
    define_workflow(w)
    apply_first_step(w)
    assert items(w, "workflow_history")["total"] == 2
    out = w.post("/api/context/remove-all", {"confirm": "remove all my context"}).json()
    assert out["memory"]["verified"] is True and out["memory"]["remnants"] == [] and out["memory"]["edges_removed"] >= 4 and out["removed"] >= 2
    assert not (w.context_dir / "relationships" / "graphs").exists()
    assert not any(c["enabled"] for c in w.get(f"{M}/state").json()["categories"])


# ── export and import ──────────────────────────────────────────────────────────────────────────────────────
def test_export_review_and_import_over_http_arrive_switched_off_and_activation_needs_a_reason(w):
    turn_on(w, "preferences")
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    pack = w.get(f"{M}/preferences/export").json()
    assert pack["manifest"]["schema"] == "aos.graph-pack/v1"
    w.post(f"{M}/preferences/delete", {"everything": True, "confirm": "delete my preferences memory"})
    rev = w.post(f"{M}/preferences/import/review", {"pack": pack}).json()
    assert rev["edges"] == 2 and rev["arrive_as"] == "disabled" and items(w, "preferences")["total"] == 0
    done = w.post(f"{M}/preferences/import/apply", {"pack": pack}).json()
    assert done["imported_edges"] == 2 and done["arrived_as"] == "disabled" and {i["status"] for i in items(w, "preferences")["items"]} == {"disabled"}
    assert w.post(f"{M}/preferences/activate", {"ids": done["edge_ids"], "reason": ""}).status_code == 422
    assert len(w.post(f"{M}/preferences/activate", {"ids": done["edge_ids"], "reason": "my own export"}).json()["activated"]) == 2
    assert w.post(f"{M}/preferences/import/review", {"pack": {"schema": "x"}}).status_code == 422


# ── who may call: the person only ──────────────────────────────────────────────────────────────────────────
def test_every_route_needs_the_persons_session_and_the_changing_ones_need_csrf_and_are_human_only(w):
    nobody = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    agent = w.connect_agent(["projects.read", "memory.read"])
    for method, path, body in (("get", f"{M}/state", None), ("post", f"{M}/categories/preferences/enabled", {"enabled": True}), ("post", f"{M}/query", {"seeds": ["a"]}),
                               ("get", f"{M}/preferences/items", None), ("post", f"{M}/preferences/delete", {"everything": True, "confirm": "delete my preferences memory"}),
                               ("get", f"/api/local-agents/{agent.record.id}/memory", None)):
        for headers in ({}, {"Authorization": f"Bearer {agent.token}"}):
            r = getattr(nobody, method)(path, headers=headers, **({"json": body} if body is not None else {}))
            assert r.status_code in (401, 403), (method, path, r.status_code)
    r = w.client.post(f"{M}/categories/preferences/enabled", json={"enabled": True})                       # a session without the CSRF header
    assert r.status_code in (401, 403)
    from agentic_os.projects import context_policies
    mine = [r for r in context_policies.ROUTES if "/memory/" in r or r.endswith("/memory")]
    assert len(mine) == 10 and all("human_only" in repr(context_policies.policy(r)) for r in mine)
    assert not any(c["enabled"] for c in w.get(f"{M}/state").json()["categories"])


# ── agents: no access without the grant AND the person's choice ────────────────────────────────────────────
def test_an_agent_reads_nothing_by_default_and_only_the_categories_the_person_chose(w):
    turn_on(w, "preferences")
    turn_on(w, "decisions")
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    ctx_entry(w, kind="rule", key="followup.skip_below", value=1000)
    no_grant = w.connect_agent(["projects.read", "sources.read"])
    out = no_grant.invoke("memory.relations.read", query="")
    assert out["http"] in (200, 403) and "Sam" not in json.dumps(out) and (out.get("status") != "ok" or out.get("output") in (None, [], {"items": []}))
    a = w.connect_agent(["projects.read", "memory.read"])
    got = a.invoke("memory.relations.read", query="")
    assert got["status"] == "ok" and got["output"]["items"] == [] and "no category" in got["output"]["note"] and "Sam" not in json.dumps(got)       # the grant alone reads nothing
    assert w.get(f"/api/local-agents/{a.record.id}/memory").json()["categories"][0] == {"category": "preferences", "on": True, "allowed": False, "chosen": False}
    assert w.put(f"/api/local-agents/{no_grant.record.id}/memory", {"categories": ["preferences"]}).status_code == 422                      # cannot authorize without the grant
    assert w.put(f"/api/local-agents/{a.record.id}/memory", {"categories": ["preferences"]}).status_code == 200
    got = a.invoke("memory.relations.read", query="")
    cats = got["output"]["items"]
    assert [c["category"] for c in cats] == ["preferences"] and "Sam" in json.dumps(cats) and "followup.skip_below" not in json.dumps(got)       # only the chosen category
    assert cats[0]["complete"] is True and cats[0]["exact"] is True and cats[0]["semantic_verification"] == "not_claimed" and cats[0]["items"][0]["provenance"]["source_id"]
    other = w.connect_agent(["projects.read", "memory.read"])
    assert other.invoke("memory.relations.read", query="")["output"]["items"] == []                                                           # per agent
    assert w.put(f"/api/local-agents/{a.record.id}/memory", {"categories": ["preferences"], "x": 1}).status_code == 422
    assert w.put("/api/local-agents/agent-nope/memory", {"categories": []}).status_code == 404
    w.post(f"/api/local-agents/{a.record.id}/revoke", {})
    assert w.app.state.relationship_memory.agent_categories(a.record.id, ("memory.read",)) == []


def test_an_agent_loses_access_when_its_grants_change_or_a_category_is_turned_off_and_after_a_restart(w):
    from agentic_os.local_agents import LocalAgentStore
    turn_on(w, "preferences")
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    a = w.connect_agent(["projects.read", "memory.read"])
    w.put(f"/api/local-agents/{a.record.id}/memory", {"categories": ["preferences"]})
    assert "Sam" in json.dumps(a.invoke("memory.relations.read", query="Sam"))
    w.post(f"{M}/categories/preferences/enabled", {"enabled": False, "confirm_delete": True})
    assert a.invoke("memory.relations.read", query="")["output"]["items"] == []
    turn_on(w, "preferences")
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    assert "Sam" in json.dumps(a.invoke("memory.relations.read", query="Sam"))                       # the choice stood while the agent's grants did
    w.restart()
    assert a.invoke("memory.relations.read", query="Sam")["output"]["items"] == []                    # never persisted: the person chooses again
    assert w.app.state.relationship_memory.enabled("preferences")                                     # but the memory itself survived the restart


def test_the_gateway_offers_the_memory_capability_only_with_its_own_grant(w):
    a = w.connect_agent(["projects.read", "sources.read"])
    from agentic_os.local_agents import GRANTABLE
    assert "memory.read" in GRANTABLE
    from agentic_os.local_agents import DEFAULT_GRANTS
    assert "memory.read" not in DEFAULT_GRANTS


# ── model egress: a model sees only what the person authorized, with provenance ────────────────────────────
def test_a_model_is_shown_memory_only_through_an_endpoint_authorized_for_the_memory_category(w):
    turn_on(w, "preferences")
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    svc = w.app.state.user_context
    assert svc.memory_lines() == []                                                                    # nothing authorized: nothing shown
    w.post("/api/model-egress", {"url": "http://127.0.0.1:9/v1", "categories": ["question", "context"]})
    assert svc.memory_lines() == []                                                                    # an endpoint for other categories is not enough
    cats = w.get("/api/model-egress").json()["categories"]
    assert "memory" in cats and "relationship memory" in cats["memory"]
    r = w.post("/api/model-egress", {"url": "http://127.0.0.1:9/v1", "categories": ["memory"]})
    assert r.status_code == 200, r.text
    lines = svc.memory_lines()
    assert lines and "recorded" in lines[1] and "user-context:local/" in "\n".join(lines) and "not verified" in lines[0]


# ── separation: a registration's end never touches user memory ─────────────────────────────────────────────
def test_removing_a_registered_folder_drops_its_session_graph_and_never_touches_user_memory(w):
    from tests.test_relationship_memory_core import _seed_session_graph
    from tests._relmem_helpers import Clock
    turn_on(w, "preferences")
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    folder = w.folder("notes", {"a.md": "# notes\n"})
    assert w.register(folder).status_code == 200
    sid = w.listing()[0]["source_id"]
    sg = w.authority.session_graphs
    assert sg is not None
    _seed_session_graph(sg, "main", sid, Clock())
    sg_dir = sg.directory
    assert sg.open("main", sid)[0].stats(sg.scope("main", sid)).edges == 1
    assert w.remove(sid).status_code == 200
    assert sg.drop("main", sid) == "none"                                                              # already dropped by the revocation
    assert not any(p.name.startswith("scope-") and p.stat().st_size for p in sg_dir.iterdir() if p.name.endswith(".graph.sqlite"))
    assert items(w, "preferences")["total"] == 2                                                       # user memory untouched
    assert str(sg_dir) != str(w.context_dir / "relationships" / "graphs")


def test_signing_out_ends_session_graphs_but_user_memory_stays(w):
    from tests.test_relationship_memory_core import _seed_session_graph
    from tests._relmem_helpers import Clock
    turn_on(w, "preferences")
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    assert w.register(w.folder("notes", {"a.md": "# notes\n"})).status_code == 200
    sid = w.listing()[0]["source_id"]
    _seed_session_graph(w.authority.session_graphs, "main", sid, Clock())
    w.signout()
    assert w.authority.session_graphs.drop("main", sid) == "none"
    c, csrf = w.session()
    assert c.get(f"{M}/preferences/items").json()["total"] == 2


# ── a learned observation becomes your own entry only by your explicit action ──────────────────────────────
def test_promoting_an_observation_over_http_is_the_persons_explicit_act_and_a_grant_or_fact_is_refused(w):
    turn_on(w, "runtime_learning")
    turn_on(w, "decisions")
    mem = w.app.state.relationship_memory
    mem.record_learning(learned="deals under 100 are never followed up", reason="seen on six applied steps", evidence_ref="followup:crm/rec_fu_1", extractor_id="r", extractor_version="1")
    eid = next(i["id"] for i in items(w, "runtime_learning")["items"] if i["relation_type"] == "x-agentic-os.learned_from")
    url = f"{M}/runtime_learning/items/{eid}/promote"
    entry_body = {"kind": "rule", "key": "followup.skip_below", "value": 100}
    for to in ("grant", "fact"):
        r = w.post(url, {"to": to, "reason": "please make it so", "confirm": True, "entry": entry_body})
        assert r.status_code == 422 and r.json()["detail"]["error"] == "promotion_refused", (to, r.text)
    assert w.post(url, {"to": "constraint", "reason": "I agree with it", "entry": entry_body}).status_code == 422                  # no confirmation
    assert w.get("/api/context/entries").json()["entries"] == []
    ok = w.post(url, {"to": "constraint", "reason": "I agree with it", "confirm": True, "entry": entry_body})
    assert ok.status_code == 200, ok.text
    got = ok.json()
    assert got["by"] and got["at"] and got["entry"]["source"] == "user" and got["entry"]["key"] == "followup.skip_below" and got["observation_authority"] == "hint"
    assert [e["key"] for e in w.get("/api/context/entries").json()["entries"]] == ["followup.skip_below"]
    assert items(w, "decisions")["total"] == 2                                                         # as the person's own rule it is now recorded as user-declared memory
    assert items(w, "runtime_learning")["items"][0]["authority"] == "hint"
    nobody = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    agent = w.connect_agent(["projects.read", "memory.read"])
    assert nobody.post(url, json={"to": "constraint", "reason": "an agent asks", "confirm": True, "entry": entry_body}, headers={"Authorization": f"Bearer {agent.token}"}).status_code in (401, 403)
    assert len(w.get("/api/context/entries").json()["entries"]) == 1


def test_the_state_describes_the_four_kinds_and_a_category_cannot_be_given_the_wrong_kinds_retention(w):
    st = w.get(f"{M}/state").json()
    assert set(st["kinds"]) == {"user_declared", "evidence_backed", "episodic", "learned"} and st["kinds"]["learned"]["authority"] == "hint"
    assert {c["category"]: c["kind"] for c in st["categories"]}["evidence_relationships"] == "evidence_backed"
    assert w.post(f"{M}/categories/runtime_learning/enabled", {"enabled": True, "retention_days": 400}).status_code == 422
