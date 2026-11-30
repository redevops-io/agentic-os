"""When the graph store is not in this installation (the shipped build until the contracts that carry it are pinned), relationship memory says "unavailable" and
nothing else changes. These tests do not need the graph package: they run with and without it, and force the absence either way."""
from __future__ import annotations

import json

import pytest

from agentic_os.user_context.relationships import MemoryUnavailable, provider
from tests._desktop_world import DesktopWorld
from tests.test_user_context_followup import DEALS, INVOICES, ONBOARDING, add_deal, define_workflow, entry as ctx_entry, propose

M = "/api/memory/relations"


@pytest.fixture
def w(tmp_path, monkeypatch):
    def gone():
        raise MemoryUnavailable("This build has no graph store (the graph part of runtime-contracts is not installed), so relationship memory is not available.")
    monkeypatch.setattr(provider, "load", gone)
    world = DesktopWorld(tmp_path, monkeypatch, apps=True)
    for d in (DEALS, ONBOARDING, INVOICES):
        world.install_app(d)
    return world


def test_the_state_says_unavailable_with_a_reason_and_every_category_is_off(w):
    st = w.get(f"{M}/state").json()
    assert st["available"] is False and "not available" in st["reason"] and st["default"] == "off" and not any(c["enabled"] for c in st["categories"])


def test_turning_a_category_on_is_refused_with_503_and_nothing_is_written(w):
    r = w.post(f"{M}/categories/preferences/enabled", {"enabled": True})
    assert r.status_code == 503 and r.json()["detail"]["error"] == "unavailable"
    assert w.get(f"{M}/preferences/items").status_code == 503
    assert w.post(f"{M}/query", {"seeds": ["a"]}).json()["results"] == {}                         # nothing is on: nothing to ask
    assert not (w.context_dir / "relationships").exists()


def test_context_followups_remove_all_and_agents_work_exactly_as_before(w):
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    add_deal(w, "Acme", 12000)
    define_workflow(w)
    p = propose(w)
    assert "memory" not in p and len(p["proposals"]) == 1
    r = w.post("/api/workflows/followup/apply", {"proposal_id": p["proposals"][0]["proposal_id"], "digest": p["proposals"][0]["digest"], "approve": ["s1"]})
    assert r.status_code == 200 and r.json()["results"][0]["result"] == "applied"
    assert w.post("/api/context/remove-all", {"confirm": "remove all my context"}).json() == {"removed": 2}
    a = w.connect_agent(["projects.read", "memory.read"])
    out = a.invoke("memory.relations.read", query="")
    assert out["status"] == "ok" and out["output"]["items"] == [] and "Sam" not in json.dumps(out)
    assert w.put(f"/api/local-agents/{a.record.id}/memory", {"categories": []}).status_code == 200


def test_the_session_graph_store_reports_unavailable_and_dropping_is_a_no_op(w):
    sg = w.authority.session_graphs
    assert sg.available()[0] is False and sg.drop("main", "src-1") == "none"
    folder = w.folder("notes", {"a.md": "# notes\n"})
    assert w.register(folder).status_code == 200
    assert w.remove(w.listing()[0]["source_id"]).status_code == 200                                # revocation does not depend on the graph store


def test_the_package_imports_without_the_graph_package(monkeypatch):
    import importlib
    import sys
    monkeypatch.setitem(sys.modules, "runtime_contracts.graph", None)                              # an import of it now fails
    monkeypatch.setattr(provider, "_API", None)
    with pytest.raises(MemoryUnavailable) as e:
        provider.load()
    assert "no graph store" in str(e.value)
    importlib.import_module("agentic_os.user_context.relationships")                               # importing the feature never needs it
