"""The boundary inventory: every code path that can cause an external effect is found by a scan, decided, and tested; none can be added without a decision.

FIXTURE-TESTED. ``agentic_os/integration/boundary_inventory.yaml`` is GENERATED (``python -m agentic_os.integration.boundary_scan --write``) from an AST scan of the
shipped code and ``boundary_decisions.yaml``. These tests are permanent: they regenerate it and fail on any difference, fail when the scan finds a write, send,
publish or charge call site that no decision covers, check that every claim of enforcement names a test that exists, and pin which code may grant a provider client
its authority. ``tests/test_outbound_bypass.py`` consumes the same file for the classification of gateway capabilities.
"""
from __future__ import annotations

import ast
import pathlib

import pytest
import yaml

from agentic_os.integration import boundary_scan as bs

ROOT = pathlib.Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "agentic_os/integration/boundary_inventory.yaml"


@pytest.fixture(scope="module")
def fresh():
    return bs.build()


@pytest.fixture(scope="module")
def committed():
    return yaml.safe_load(INVENTORY.read_text())


def test_the_committed_inventory_is_exactly_what_the_scan_and_the_decisions_generate(fresh):
    assert INVENTORY.read_text() == bs.dump(fresh), "regenerate it: python -m agentic_os.integration.boundary_scan --write (and read the diff: a new row is a new decision)"


def test_no_code_path_with_an_external_effect_is_undecided(fresh):
    assert bs.undecided(fresh) == [], "the scan found a write, send, publish or charge call site, or a side-effecting capability, that boundary_decisions.yaml does not cover"


def test_every_decision_names_a_module_the_scan_still_finds():
    decisions = bs.load_decisions()
    found = bs.scan()
    stale = [m for m in (decisions.get("modules") or {}) if m not in found]
    assert not stale, f"decisions for modules the scan no longer finds (remove them, or they hide a rename): {stale}"
    for m, d in (decisions.get("modules") or {}).items():
        for sym in (d.get("symbols") or {}):
            known = set(found[m].symbols) | set(found[m].from_env) | set(found[m].capabilities) if m in found else set()
            assert sym in known, f"{m}: a decision for symbol {sym}, which the scan does not find"


def test_every_row_uses_the_vocabulary_and_says_what_it_needs(committed):
    seen = set()
    for r in committed["rows"]:
        where = f"{r['path']}::{r['symbol']}"
        assert r["enforcement"] in bs.ENFORCEMENTS, where
        assert r["effect"] in bs.EFFECTS, f"{where}: effect {r['effect']!r}"
        assert where not in seen, f"duplicate row {where}"
        seen.add(where)
        if r["enforcement"] == "DIRECT-CLIENT":
            assert r["owner_decision"] and r["plan"], f"{where}: a direct client is allowed only with an owner decision and a plan to migrate or retire it"
        if r["owner_decision"]:
            assert r["plan"], f"{where}: an owner decision needs the plan the owner is deciding on"
        if r["enforcement"] in ("GUARDED", "EQUIVALENT", "LEGACY-PROPOSE-ONLY") and not r["derived"] and r["kind"] != "from_env" and not r["transport"]:
            assert r["evidence"], f"{where}: {r['enforcement']} must name the test that shows it"
        if r["enforcement"] == "READ-ONLY" and r["detected_max"] in ("write", "send") and not r["derived"]:
            assert r["note"], f"{where}: a write-looking call claimed read-only must say why"
        if r["enforcement"] in ("LOCAL", "TEST-ONLY") and r["detected_max"] in ("send", "publish", "charge"):
            assert r["note"], f"{where}: a send-looking seam claimed {r['enforcement']} must say why"


def test_every_evidence_reference_is_a_test_that_exists(committed):
    cache = {}
    for r in committed["rows"]:
        for ref in r["evidence"]:
            path, _, name = ref.partition("::")
            assert name, f"{ref}: evidence is 'path::test_name'"
            if path not in cache:
                f = ROOT / path
                assert f.exists(), f"{ref}: no such file"
                cache[path] = {n.name for n in ast.walk(ast.parse(f.read_text())) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
            assert name in cache[path], f"{ref}: no such test"


def test_a_guarded_or_equivalent_row_has_no_unguarded_write_site_except_a_named_transport(committed):
    """The static test for a new client: a symbol claimed GUARDED/EQUIVALENT must have every write, send, publish or charge call site inside a function carrying
    ``@provider_effect`` (or calling ``require_dispatch``) or in a ``GovernedAdapter``; a shared transport helper is named as such and its callers are scanned."""
    bad = [f"{r['path']}::{r['symbol']} ({r['unguarded_writes']} site(s))" for r in committed["rows"]
           if r["enforcement"] in ("GUARDED", "EQUIVALENT") and r["unguarded_writes"] and not r["transport"]]
    assert not bad, "\n".join(bad)


def test_a_new_provider_client_that_writes_without_the_guard_is_found(tmp_path, monkeypatch):
    """The scan, run on a module that posts to a provider with no guard and no decision, reports it undecided; with the decorator it is guarded."""
    src = ("import httpx\n\n"
           "class NewClient:\n"
           "    def create(self, body):\n"
           "        return httpx.post('https://provider.invalid/x', json=body)\n")
    f = tmp_path / "newclient.py"
    f.write_text(src)
    import ast as _ast
    v = bs._Visitor(src.splitlines())
    v.visit(_ast.parse(src))
    sites = v.sites["NewClient"]
    assert [(s.kind, s.guarded) for s in sites] == [("write", False)]
    guarded_src = src.replace("    def create", "    @provider_effect('crm.person.upsert')\n    def create").replace("import httpx", "import httpx\nfrom agentic_os.dispatch_guard import provider_effect")
    v2 = bs._Visitor(guarded_src.splitlines())
    v2.visit(_ast.parse(guarded_src))
    assert [(s.kind, s.guarded) for s in v2.sites["NewClient"]] == [("write", True)]
    doc = bs.build({"agentic_os/new/newclient.py": bs.Found("agentic_os/new/newclient.py", ["httpx"], {"NewClient": sites})}, {"modules": {}, "prefixes": {}})
    assert bs.undecided(doc) == ["agentic_os/new/newclient.py::NewClient"]


def test_a_helper_call_with_a_write_verb_is_a_write_site_of_its_caller():
    src = ("import urllib.request\n\n"
           "def _http(method, url):\n"
           "    return urllib.request.urlopen(urllib.request.Request(url, method=method))\n\n"
           "class C:\n"
           "    def search(self):\n"
           "        return _http('POST', 'https://x.invalid/search')  # boundary: read (a search query)\n"
           "    def create(self):\n"
           "        return _http('POST', 'https://x.invalid/things')\n")
    tree = ast.parse(src)
    first = bs._Visitor(src.splitlines())
    first.visit(tree)
    v = bs._Visitor(src.splitlines(), {"_http": False})
    v.visit(tree)
    assert [(s.kind, s.guarded) for s in v.sites["C"]] == [("read", False), ("write", False)]


# ═══ who may grant a provider client its authority (AST) ═══════════════════════════════════════════════
PKG = ROOT / "agentic_os"
#: the only modules allowed to enter each authority; a client that granted itself one would be the bypass
ALLOWED_ENTRY = {"boundary_dispatch": {"integration/outbound.py"}, "equivalent_enforcement": {"governed_writes/service.py"}}
#: direct_provider_opt_in is for local use and tests: never in shipped code
FORBIDDEN_IN_SHIPPED = {"direct_provider_opt_in"}


def _calls(name: str):
    for p in PKG.rglob("*.py"):
        if "__pycache__" in p.parts or p.name == "dispatch_guard.py":
            continue
        for n in ast.walk(ast.parse(p.read_text())):
            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) == name:
                yield p.relative_to(PKG).as_posix(), n.lineno


@pytest.mark.parametrize("authority", sorted(ALLOWED_ENTRY))
def test_only_the_boundary_and_governed_writes_can_put_a_provider_client_in_authority(authority):
    outside = [f"{rel}:{ln}" for rel, ln in _calls(authority) if rel not in ALLOWED_ENTRY[authority]]
    assert not outside, f"{authority}( may be entered only by {sorted(ALLOWED_ENTRY[authority])}: {outside}"
    assert any(True for _ in _calls(authority)), f"{authority} is entered nowhere: the guard would refuse everything"


@pytest.mark.parametrize("name", sorted(FORBIDDEN_IN_SHIPPED))
def test_no_shipped_module_opts_in_to_direct_provider_calls(name):
    assert not list(_calls(name)), f"{name}( is for a developer's shell and for tests"


def test_the_guard_state_is_touched_only_by_the_guard():
    offenders = []
    for p in PKG.rglob("*.py"):
        if "__pycache__" in p.parts or p.name == "dispatch_guard.py":
            continue
        for n in ast.walk(ast.parse(p.read_text())):
            if isinstance(n, ast.Name) and n.id in ("_ACTIVE", "_OPT_IN", "_Authority"):
                offenders.append(f"{p.relative_to(PKG)}:{n.lineno} {n.id}")
            if isinstance(n, ast.Attribute) and n.attr in ("_ACTIVE", "_OPT_IN", "_Authority"):
                offenders.append(f"{p.relative_to(PKG)}:{n.lineno} {n.attr}")
    assert not offenders, "\n".join(offenders)


# ═══ evidence cited by the decisions that has no better home ═══════════════════════════════════════════
def test_the_reconcile_probes_are_get_only():
    """The probes are named send, publish and refund because they ask whether that effect happened; their transport is GET-only (and says so)."""
    from agentic_os.mission.probe_adapters import _common
    src = (PKG / "mission/probe_adapters/_common.py").read_text()
    assert "GET-only" in src and "httpx.get(" in src and "httpx.post(" not in src and "httpx.request(" not in src
    for name in ("gmail", "lago", "postiz"):
        text = (PKG / f"mission/probe_adapters/{name}.py").read_text()
        tree = ast.parse(text)
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and n.attr in ("post", "put", "patch", "delete", "sendmail", "send_message"):
                pytest.fail(f"{name}.py:{n.lineno} calls .{n.attr}: a probe must not write")
    assert callable(_common.httpx_get)


def test_the_voice_integration_declares_capabilities_that_only_propose():
    """The voice integration's request_* capabilities are proposals handed to the host's port; the file imports no provider client."""
    path = ROOT / "integrations/voice-pipecat/src/agentic_os_voice/capabilities.py"
    tree = ast.parse(path.read_text())
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not imported & {"httpx", "requests", "urllib", "smtplib", "socket", "boto3", "subprocess"}, imported
    assert 'ApprovalPolicy' in path.read_text() and ("MANDATORY" in path.read_text() or "REQUIRED" in path.read_text())
