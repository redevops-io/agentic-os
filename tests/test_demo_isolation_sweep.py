"""The app never shows demo or sample data, or invents state, on a real installation (the packaged profile), whatever state the installation is in.

The hosted demo's data is the sample provider's. Its words are collected AUTOMATICALLY (packaging/acceptance/demo_isolation.py: the sample sidecar is swept and asked the
corpus, the sample fixtures are called in process, and what an empty real installation says by itself is subtracted), and the packaged sidecar is booted in four states:
empty; partially configured; disconnected (agent, folder and model endpoint connected and then revoked); previously configured (restart over an existing data directory).
Every GET route the app publishes is requested in each state, with sample identifiers in every path parameter."""
from __future__ import annotations

import pytest

from tests._demo_isolation_support import COMMAND, REPO, di, root, sentinels, state

STATES = di.STATES


def swept(name):
    ins = state(name)
    sent, foreign, _ = sentinels()
    if not hasattr(ins, "_swept"):
        ins._swept = di.run_sweep(ins, sent, foreign)
    return ins, ins._swept


@pytest.mark.parametrize("name", STATES)
def test_every_get_route_is_free_of_sample_data_in_every_install_state(name):
    ins, (results, problems) = swept(name)
    assert problems == [], "\n".join(problems[:40])
    assert len(results) >= 150          # the routes' own list, times the parameter values: not a handful of paths


@pytest.mark.parametrize("name", STATES)
def test_the_install_is_really_in_the_state_it_is_named_for(name):
    ins, _ = swept(name)
    get = ins.target.get
    entries = get("/api/context/entries")[1]["entries"]
    agents = get("/api/local-agents")[1]["agents"]
    apps = get("/api/applications")[1]["applications"]
    approvals = get("/api/approvals")[1]
    egress = get("/api/model-egress")[1]["endpoints"]
    sources = get("/api/projects/main/sources")[1]
    if name == "empty":
        assert (entries, agents, apps, egress, sources) == ([], [], [], [], [])
        assert {k: v for k, v in approvals.items() if k != "status"} == {"waiting": [], "recent": [], "problems": []}
        assert approvals["status"]["state"] == "ok" and approvals["status"]["count"] == 0
    elif name == "partial":
        assert len(sources) == 1 and sources[0]["kind"] == "files" and len(entries) == 1 and agents == [] and apps == []
    elif name == "disconnected":
        assert sources == [] and egress == [] and apps == [] and entries == []
        assert len(agents) == 1 and agents[0]["active"] is False and agents[0]["revoked_at"]       # connected once, revoked since
    else:
        assert {e["kind"] for e in entries} == {"term", "objective"} and [a["active"] for a in agents] == [True]
        assert [a["app_id"] for a in apps] == ["field-notes"] and len(approvals["waiting"]) == 1 and len(sources) == 1
        assert any(r["state"] == "executed_verified" for r in approvals["recent"])


@pytest.mark.parametrize("name", STATES)
def test_the_flags_are_honest_and_the_lists_stay_empty(name):
    ins, (results, _) = swept(name)
    projects = results["/api/projects"][1]
    assert projects == [{"id": "main", "name": "Operations", "health": "unknown", "health_detail": "no health check has run on this installation",
                    "health_check": {"state": "unchecked", "result": None, "detail": "no health check has run on this installation"}, "sample": False}]     # nothing was checked: not "ok"
    cfg = results["/api/ui-config"][1]
    assert cfg["projections"]["basis"] != "sample" and cfg["drilldown"]["mounted"] is False
    mine = di.own_approvals(results["/api/approvals"][1]["waiting"])          # what really waits in this installation's own Approvals is its person's, and the only thing listed
    for suffix in ("missions", "workflows", "attention", "discovery", "templates", "activity"):
        assert results["/api/projects/main/" + suffix][1] == [] or (suffix == "attention" and di._only_own_approvals(results["/api/projects/main/attention"][1], mine, "id")), suffix
    assert len(results["/api/projects/main/attention"][1]) == len(mine)
    apps = results["/api/projects/main/apps"][1]
    assert apps == [] or (di.is_catalogue(apps) and {a["state"] for a in apps} == {"NOT_CONNECTED"}), apps          # empty, or the catalogue of what could be connected: none connected
    runtime = results["/api/projects/main/runtime"][1]
    # the runtime reports what this installation really has (audit TF-1): the sources the person registered, no app, no model
    assert runtime["apps"] == [] and runtime["models"] == [] and len(runtime["sources"]) == ins.sources_expected
    today = results["/api/projects/main/today"][1]
    assert len(today["items"]) == len(mine) and all(i["source_app"] == "Approvals" for i in today["items"])
    assert today["basis"] == "none" and today["simulated_actions"] is False
    assert len(results["/api/projects/main/priorities"][1]["surfaced"]) == len(mine) and di._only_own_approvals(results["/api/projects/main/priorities"][1]["surfaced"], mine, "candidate_id")
    assert results["/api/app-directory"][1]["apps"] == []
    assert results["/api/projects/main/deployment-inspection"][1]["connected"] is False
    assert results["/api/projects/main/social-intelligence"][1]["observations"] == 0
    # a sample project id is not a project here: nothing is listed under it
    for suffix in ("missions", "sources", "activity"):
        assert results["/api/projects/customer-ops/" + suffix][1] == [], suffix


def test_the_documented_ui_config_label_is_the_only_flag_accepted():
    """``data_source: sample`` of GET /api/ui-config (no runtime drill-down store mounted) is documented and named; the same words anywhere else are a leak."""
    assert di.flags_of("/api/ui-config", {"data_source": "sample", "projections": {"basis": "unreported"}}) == []
    assert di.flags_of("/api/ui-config", {"projections": {"basis": "sample"}}) == ["basis='sample'"]
    assert di.flags_of("/api/projects/main/runtime", {"data_source": "sample"}) == ["data_source='sample'"]


def test_the_packaged_installation_serves_no_fixtures_even_when_asked_to():
    """PROJECTS_PROVIDER=sample on the packaged profile is refused, not honoured: the production profile never serves fixtures."""
    ins = di.Install("ask-sample", root(), COMMAND, str(REPO), {"PROJECTS_PROVIDER": "sample"})
    with pytest.raises(RuntimeError) as e:
        ins.start()
    assert "PROJECTS_PROVIDER=sample is refused" in str(e.value)


@pytest.mark.parametrize("name", STATES)
def test_writes_named_after_sample_things_answer_with_no_sample_and_claim_no_connection(name):
    ins, _ = swept(name)
    sent, _, _ = sentinels()
    before = ins.snapshot()
    assert di.check_probes(ins, sent) == []
    assert ins.snapshot() == before        # none of them changed what the person can read


def test_a_database_without_an_address_is_asked_for_not_assumed():
    ins, _ = swept("empty")
    s, out = ins.target.send("POST", "/api/sources/propose", {"project_id": "main", "text": "use the postgres database as context"})
    assert s == 200 and out["sources"] == [] and "Nothing was assumed" in " ".join(out["questions"])
    s, out = ins.target.send("POST", "/api/sources/propose", {"project_id": "main", "text": "use the database on db.example.org/mydb as context"})
    assert "db.example.org/mydb" in [x["location"] for x in out["sources"] if x["kind"] == "database"]      # an address the person gave is used as given


def test_the_route_list_is_the_apps_own_and_nothing_but_static_assets_is_left_out():
    """Routes come from the app's OpenAPI document. A GET route that OpenAPI hides must be a documented static asset."""
    ins, _ = swept("empty")
    from fastapi.testclient import TestClient            # noqa: F401  (the in-process app is built only to list its routes)
    import os
    from agentic_os.local_capability import LocalCapability
    from agentic_os.projects_api import LiveProjectionProvider, create_app
    keep = {k: os.environ.get(k) for k in ("AGENTIC_OS_APPS", "AGENTIC_OS_LOCAL_AGENTS_DIR")}
    try:
        app = create_app(LiveProjectionProvider(), capability=LocalCapability(port=8787))
        hidden = di.router_routes_from_source(app)
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    published = {r["path"] for r in di.get_routes(ins.target)}
    missing = sorted(p for p in hidden if p not in published and not di.is_static(p))
    # routes the in-process app lacks because the desktop profile mounts them (agents, applications, approvals) are published by the sidecar, not missing from it
    assert missing == [], missing
    assert len(published) >= 45
    swept_paths = {p.split("?")[0] for p in swept("empty")[1][0]}
    for r in di.get_routes(ins.target):
        concrete = [p for p in swept_paths if p.count("/") == r["path"].count("/")]
        assert concrete, "no request was made for %s" % r["path"]


@pytest.mark.parametrize("name", STATES)
def test_the_backend_says_nothing_is_there_where_the_ui_still_paints_demo_chrome(name):
    """The pinned Projects UI draws "Next: Draft response, Create mission, Track topic" and a "live" chip on Work > Social, and a "fixture" chip on Connections > Deployment health,
    whatever it is sent (packaging/acceptance/demo_isolation.py KNOWN_UI_FINDINGS). What the backend can do is send the strictest honest values; they are pinned here."""
    ins, (results, _) = swept(name)
    social = results["/api/projects/main/social-intelligence"][1]
    assert social["data_source"].startswith("none") and social["sources"] == [] and social["proposed_actions"] == [] and social["opportunity_cards"] == []
    assert social["observations"] == 0 and social["opportunities"]["total"] == 0 and social["market_signals"] == 0
    inspection = results["/api/projects/main/deployment-inspection"][1]
    assert inspection["boundary"]["inspection"] == "unavailable" and inspection["connected"] is False and inspection["target"] == ""
    assert inspection["kpis"] == [] and inspection["findings"] == [] and inspection["proposed_actions"] == [] and inspection["governed_action"] is None
    assert inspection["finding_count"] is None and not inspection.get("sample_sources")      # nothing was inspected: no count
