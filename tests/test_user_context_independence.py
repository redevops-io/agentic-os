"""Your context works identically when relationship memory is off, unavailable or REMOVED from the build.

Three states are exercised through the same flows (save context, define and apply a follow-up, remove everything, register and remove a folder, connect an agent):

* off (the default): covered by tests/test_user_context_*.py, which pass unchanged;
* unavailable: the graph package is absent (tests/test_relationship_memory_unavailable.py, and these tests with ``provider.load`` failing);
* removed: the whole ``agentic_os.user_context.relationships`` package cannot be imported. Nothing in the user-context code may import it at module level.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from tests._desktop_world import DesktopWorld
from tests.test_user_context_followup import DEALS, INVOICES, ONBOARDING, add_deal, define_workflow, entry as ctx_entry, propose

ROOT = Path(__file__).resolve().parent.parent
OPTIONAL = ("agentic_os.user_context.relationships", "agentic_os.projects.memory_api", "agentic_os.knowledge.session_graphs")


def module_level_imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = []
    for node in tree.body:                                         # top level only, including inside a try block
        for n in ast.walk(node) if isinstance(node, ast.Try) else [node]:
            if isinstance(n, ast.ImportFrom):
                out.append((n.module or "", n.lineno, isinstance(node, ast.Try)))
            elif isinstance(n, ast.Import):
                out += [(a.name, n.lineno, isinstance(node, ast.Try)) for a in n.names]
    return out


def test_no_user_context_module_imports_relationship_memory_at_import_time_except_guarded():
    core = [*sorted((ROOT / "agentic_os" / "user_context").glob("*.py")), ROOT / "agentic_os" / "sidekick" / "followup.py", ROOT / "agentic_os" / "model_egress.py",
            ROOT / "agentic_os" / "desktop_sources.py", ROOT / "agentic_os" / "local_agents.py"]
    for p in core:
        for mod, line, guarded in module_level_imports(p):
            assert not mod.startswith(OPTIONAL), (p.name, line, mod)
    # the one module that mounts the feature imports it only inside a try/except ImportError, and nothing else imports memory_api at the top
    ctx = [(m, g) for m, _, g in module_level_imports(ROOT / "agentic_os" / "projects" / "context_api.py") if m.startswith("agentic_os.user_context.relationships")]
    assert ctx == [("agentic_os.user_context.relationships", True)]
    assert not [m for m, _, _ in module_level_imports(ROOT / "agentic_os" / "projects_api.py") if m.startswith(OPTIONAL)]


def test_the_user_context_package_does_not_load_the_memory_package_or_the_graph_package(tmp_path):
    import subprocess
    code = ("import sys, agentic_os.user_context, agentic_os.sidekick.followup, agentic_os.model_egress\n"
            "bad = [m for m in sys.modules if m.startswith(('agentic_os.user_context.relationships', 'runtime_contracts.graph'))]\n"
            "print(bad)")
    import os
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
                         cwd=str(tmp_path), timeout=60)
    assert out.stdout.strip().endswith("[]"), (out.stdout, out.stderr[-300:])


@pytest.fixture
def removed(monkeypatch):
    """The relationship-memory code is not part of this build: importing it fails, and the modules that mount it are imported afresh."""
    saved = {n: sys.modules.get(n) for n in list(sys.modules) if n.startswith(("agentic_os.user_context.relationships", "agentic_os.projects.context_api", "agentic_os.projects.memory_api",
                                                                              "agentic_os.knowledge.session_graphs"))}
    for n in saved:
        sys.modules.pop(n, None)
        parent, _, leaf = n.rpartition(".")
        if parent in sys.modules and sys.modules[parent] is not None and hasattr(sys.modules[parent], leaf):
            delattr(sys.modules[parent], leaf)                      # `from pkg import submodule` would otherwise find the module that has the feature
    for n in ("agentic_os.user_context.relationships", "agentic_os.projects.memory_api", "agentic_os.knowledge.session_graphs"):
        sys.modules[n] = None                                      # an import of it now raises ImportError
    yield
    for n in [m for m in sys.modules if m.startswith(("agentic_os.user_context.relationships", "agentic_os.projects.context_api", "agentic_os.projects.memory_api",
                                                      "agentic_os.knowledge.session_graphs"))]:
        sys.modules.pop(n, None)
        parent, _, leaf = n.rpartition(".")
        if parent in sys.modules and sys.modules[parent] is not None and hasattr(sys.modules[parent], leaf):
            delattr(sys.modules[parent], leaf)                      # `from pkg import submodule` would otherwise find the module imported without the feature
    sys.modules.update({n: m for n, m in saved.items() if m is not None})
    for n, m in saved.items():
        parent, _, leaf = n.rpartition(".")
        if m is not None and parent in sys.modules:
            setattr(sys.modules[parent], leaf, m)


def flows(w):
    ctx_entry(w, kind="preference", key="followup.owner", value="Sam")
    ctx_entry(w, kind="rule", key="followup.skip_below", value=100)
    add_deal(w, "Acme", 12000)
    define_workflow(w)
    p = propose(w)
    assert "memory" not in p and len(p["proposals"]) == 1
    r = w.post("/api/workflows/followup/apply", {"proposal_id": p["proposals"][0]["proposal_id"], "digest": p["proposals"][0]["digest"], "approve": ["s1"]})
    assert r.status_code == 200 and r.json()["results"][0]["result"] == "applied"
    pack = w.get("/api/context/export").json()
    assert pack["count"] == 3
    folder = w.folder("notes", {"a.md": "# notes\n"})
    assert w.register(folder).status_code == 200
    assert w.remove(w.listing()[0]["source_id"]).status_code == 200
    a = w.connect_agent(["projects.read", "sources.read", "memory.read"])
    assert w.get("/api/context/state").json()["entries"] == 3 and a.record.id
    out = w.post("/api/context/remove-all", {"confirm": "remove all my context"})
    assert out.status_code == 200 and out.json() == {"removed": 3}                         # exactly the response of a build without the feature


def test_user_context_works_identically_when_the_memory_package_is_removed_from_the_build(tmp_path, monkeypatch, removed):
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    for d in (DEALS, ONBOARDING, INVOICES):
        w.install_app(d)
    assert w.app.state.user_context.memory is None and not hasattr(w.app.state, "relationship_memory")
    assert w.authority.session_graphs is None
    flows(w)
    assert w.get("/api/memory/relations/state").status_code == 404                           # the routes do not exist
    assert w.app.state.user_context.memory_lines() == []
    out = w.connect_agent(["projects.read", "memory.read"]).invoke("memory.relations.read", query="")
    assert "Sam" not in str(out)


def test_user_context_works_identically_when_the_graph_package_is_unavailable(tmp_path, monkeypatch):
    from agentic_os.user_context.relationships import MemoryUnavailable, provider

    def gone():
        raise MemoryUnavailable("not installed")
    monkeypatch.setattr(provider, "load", gone)
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    for d in (DEALS, ONBOARDING, INVOICES):
        w.install_app(d)
    flows(w)
    r = w.get("/api/memory/relations/state")
    assert r.json()["available"] is False


def test_user_context_works_identically_when_memory_is_present_but_off(tmp_path, monkeypatch):
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    for d in (DEALS, ONBOARDING, INVOICES):
        w.install_app(d)
    flows(w)
    assert not (w.context_dir / "relationships").exists()
