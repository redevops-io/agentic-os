"""The integrated-journey release gate (packaging/acceptance/integrated_journey): the gate list and the harness say the same thing, a step is
never recorded as passed without having run, the model front records what the model really answered, and the read-back refuses what is not
a loopback application. Standard library only: nothing here starts the product, the suite or a browser."""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import textwrap
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
IJ = REPO / "packaging" / "acceptance" / "integrated_journey"
sys.path.insert(0, str(IJ))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, IJ / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


cores = _load("cores")
model_server = _load("model_server")
mcp_stdio = _load("mcp_stdio")
suite = _load("suite")
platforms = _load("platforms")
journey = _load("journey")
team_journey = _load("team_journey")
MANIFEST = json.loads((REPO / "packaging" / "acceptance" / "required_gates.json").read_text(encoding="utf-8"))
GATES = {g["id"]: g for g in MANIFEST["manual_gates"] if g["id"].startswith("integrated-journey-")}


DESKTOP = {"integrated-journey-macos-dmg", "integrated-journey-macos-store", "integrated-journey-linux-deb", "integrated-journey-linux-snap"}
TEAM = "integrated-journey-team-template4"


def test_the_required_platforms_are_registered_with_every_step_of_the_harness():
    """macOS DMG, the macOS Store build, Linux deb AND snap (the owner's list); Windows follows and does not block."""
    assert set(GATES) == DESKTOP | {TEAM}
    ids = [r["id"] for r in journey.step_table()]
    assert len(ids) == len(set(ids))
    for g in (GATES[i] for i in DESKTOP):
        assert g["required"] == ids and g["min_pass"] == len(ids)
        assert g["list"] == "steps" and g["id_key"] == "id" and g["status"] == "status" and g["file"] == "journey.json"
        assert g["require_equals"]["verdict"] == "PASS" and g["require_equals"]["model_server.is_language_model"] is True
        assert g["require_equals"]["schema"] == journey.SCHEMA
        assert g["scope"] == "qualification" and g["class"] == "real-service"
        # a qualifying run only: the suite this run started through the public bootstrap, and the installer journey.json names is tested.json's
        assert g["require_equals"]["qualifying"] is True and g["require_equals"]["suite.bootstrap"] == "deploy/apps/suite.sh up"
        assert g["require_equals"]["suite.given_manifest"] is False and g["require_equals"]["suite.given_command"] is False
        assert g["bind_sha256"] == "installer_sha256"
    assert {g["require_equals"]["platform"] for g in (GATES[i] for i in DESKTOP)} == {"macos-dmg", "macos-store", "linux-deb", "linux-snap"}
    assert GATES["integrated-journey-macos-dmg"]["binds"] == GATES["integrated-journey-linux-deb"]["binds"] == "unsigned-installer"
    assert "binds" not in GATES["integrated-journey-macos-store"]       # the Store build is not one of the desktop installers: bound by its APP-DIGEST
    assert GATES["integrated-journey-macos-store"]["require_equals"]["installer.app_digest_matches"] is True
    assert GATES["integrated-journey-macos-store"]["require_equals"]["installer.copy_bound_to_given"] is True


def test_the_month_end_correction_is_a_team_template_one_desktop_step_and_its_own_required_gate():
    """Owner decision 2026-12-18: template 4 needs a second approver, so it is offered on team deployments only. On a desktop the gate
    checks that it is not offered and cannot be run; it is run, approved by a second person and read back on a team deployment."""
    tpls = {t["id"]: t for t in json.loads((IJ / "templates.json").read_text(encoding="utf-8"))["templates"]}
    team = [i for i, t in tpls.items() if t.get("scope") == "team"]
    assert team == ["month-end-payment-correction"] and tpls[team[0]]["approver"] == "second-person"
    desktop = {r["id"] for r in journey.step_table()}
    assert "month-end-payment-correction-team-only" in desktop
    assert not {f"month-end-payment-correction-{k}" for k in ("launch", "approve", "refuse", "repeat")} & desktop
    g, ids = GATES[TEAM], [r["id"] for r in team_journey.step_table()]
    assert len(ids) == len(set(ids)) and g["required"] == ids and g["min_pass"] == len(ids)
    assert {"team-people", "correction-launcher-refused", "correction-same-person-refused", "correction-unmapped-refused",
            "correction-refuse", "correction-approve", "correction-repeat"} <= set(ids)
    assert g["require_equals"] == {"schema": journey.SCHEMA, "platform": team_journey.PLATFORM, "verdict": "PASS", "qualifying": True,
                                   "suite.bootstrap": "deploy/apps/suite.sh up", "suite.given_manifest": False, "suite.given_command": False,
                                   "projects_image.is_compose_pin": True, "repo_commit_from": "git"}
    assert g["scope"] == "qualification" and g["class"] == "real-service" and g["file"] == "journey.json" and "binds" not in g
    assert g["bind_sha256"] == "projects_image_sha256" and "projects_image" in g["require_keys"]
    assert team_journey.TEMPLATE["id"] == "month-end-payment-correction"


def test_the_team_gate_compares_people_one_person_holds_two_credentials_and_the_unmapped_one_names_nobody(tmp_path):
    """Separation of duties compares people (AGENTIC_OS_PEOPLE), never credential names."""
    a = argparse.Namespace(out=tmp_path / "team", repo=REPO, suite_build=False, suite_timeout=10, projects_image="", keep_suite=False, only=[])
    j = team_journey.TeamJourney(a)
    j.ctx["tenant"] = "summit-roofing"
    holders = {c: p for p, cs in j.people().items() for c in cs}
    assert holders["operator"] == holders["admin"] != holders["approver:summit-roofing"]       # robin: two credentials; sam: one
    assert "approver:summit-roofing" not in {c for cs in j.people(unmapped_approver=True).values() for c in cs}


def test_the_team_gate_records_a_blocked_step_as_a_failure_and_writes_the_same_schema(tmp_path):
    a = argparse.Namespace(out=tmp_path / "team", repo=REPO, suite_build=False, suite_timeout=10, projects_image="", keep_suite=False, only=[])
    j = team_journey.TeamJourney(a)
    j.out.mkdir(parents=True)
    assert not j.run_step("suite-up", lambda: (_ for _ in ()).throw(journey.StepFailed("no docker")))
    assert not j.run_step("team-deployment", lambda: None)
    doc = json.loads((j.out / "journey.json").read_text())
    assert doc["schema"] == journey.SCHEMA and doc["platform"] == "team-hosted" and doc["verdict"] == "FAIL"
    assert j.steps["team-deployment"]["blocked_by"] == ["suite-up"]


def test_every_template_is_four_steps_and_every_effect_names_a_probe_that_exists():
    tpls = json.loads((IJ / "templates.json").read_text(encoding="utf-8"))["templates"]
    assert [t["id"] for t in tpls] == ["lead-to-followup", "overdue-invoice-recovery", "support-escalation", "month-end-payment-correction"]
    ids = {r["id"] for r in journey.step_table()}
    for t in tpls:
        if t.get("scope") != "team":
            assert {f"{t['id']}-{k}" for k in ("launch", "approve", "refuse", "repeat")} <= ids
        assert t["effects"] and t["approver"] in ("same-person", "second-person")
        for e in t["effects"]:
            assert isinstance(e["delta"], int) and e["delta"] >= 1
            for p in e.get("any_of") or [e]:
                assert p["core"] in cores.CLIENTS and callable(getattr(cores.CLIENTS[p["core"]], p["probe"], None)), p


def _journey(tmp_path, **kw):
    a = argparse.Namespace(platform="macos-dmg", installer=tmp_path / "x.dmg", out=tmp_path / "out", repo=REPO, only=[], browser="chromium", headed=False,
                           model_server="builtin", model_path="", model_alias="m", suite_cmd="", suite_manifest="", suite_timeout=10, keep_suite=False,
                           os_store_record="", suite_build=False)
    for k, v in kw.items():
        setattr(a, k, v)
    j = journey.Journey(a)
    j.out.mkdir(parents=True)
    return j


def test_a_step_whose_prerequisite_failed_is_a_failure_that_names_it_never_a_pass(tmp_path):
    j = _journey(tmp_path)
    assert not j.run_step("install", lambda: (_ for _ in ()).throw(journey.StepFailed("no installer")))
    ran = []
    assert not j.run_step("first-start", lambda: ran.append(1))
    assert ran == []
    s = j.steps["first-start"]
    assert s["status"] == "fail" and s["blocked_by"] == ["install"] and "not run" in s["detail"]
    doc = json.loads((j.out / "journey.json").read_text())
    assert doc["verdict"] == "FAIL" and doc["summary"]["first_failures"] == ["install"]
    assert all(st["status"] != "pass" for st in doc["steps"])


def test_an_unexpected_error_is_a_failed_step_with_its_reason(tmp_path):
    j = _journey(tmp_path)
    assert not j.run_step("model-server", lambda: 1 / 0)
    assert j.steps["model-server"]["status"] == "fail" and "ZeroDivisionError" in j.steps["model-server"]["detail"]


def test_the_front_records_the_completion_the_server_returned_and_maps_only_the_alias(tmp_path):
    ep = model_server.ModelEndpoint("builtin", "", tmp_path / "m", "journey-model")
    try:
        with urllib.request.urlopen(ep.url + "/models", timeout=10) as r:
            assert [m["id"] for m in json.loads(r.read())["data"]] == ["journey-model"]
        for stream in (False, True):
            body = json.dumps({"model": "journey-model", "stream": stream, "messages": [{"role": "user", "content": "remind the customer"}]}).encode()
            req = urllib.request.Request(ep.url + "/chat/completions", data=body, method="POST", headers={"content-type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                assert r.status == 200
        calls = ep.calls_now()
        got = model_server.answered(calls)
        assert len(got) == 2 and all(c["completion_tokens"] > 0 and c["finish_reason"] == "stop" for c in got)
        assert {c["stream"] for c in got} == {False, True}
        assert "remind" not in (tmp_path / "m" / "calls.jsonl").read_text()     # lengths and hashes only, never the words
        assert ep.describe()["is_language_model"] is False                       # the builtin server never passes for a model
    finally:
        ep.stop()


def test_credential_aliases_reach_only_the_configured_model(tmp_path):
    models = []

    class Strict(_Model):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            models.append(body["model"])
            self._json({"ok": True})

    srv = model_server._Threaded(("127.0.0.1", 0), Strict)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    front = model_server.RecordingFront(f"http://127.0.0.1:{srv.server_port}", "primary", "real", tmp_path / "calls")
    try:
        alias = journey.Journey.MODEL_KEY_ALIAS
        front.aliases = (front.alias, alias, alias + "-2")
        for name in (*front.aliases, "unrelated"):
            with urllib.request.urlopen(front.url + "/chat/completions", data=json.dumps({"model": name}).encode(), timeout=5):
                pass
        assert models == ["real", "real", "real", "unrelated"]
    finally:
        front.close()
        srv.shutdown()
        srv.server_close()


def test_a_reply_without_tokens_or_text_is_not_an_answer():
    assert model_server.answered([{"completion": True, "status": 200, "completion_tokens": 0, "text_chars": 5}]) == []
    assert model_server.answered([{"completion": True, "status": 200, "completion_tokens": 3, "text_chars": 0}]) == []
    assert model_server.answered([{"completion": True, "status": 500, "completion_tokens": 3, "text_chars": 4}]) == []


def test_the_front_refuses_a_model_server_that_is_not_on_loopback(tmp_path):
    with pytest.raises(ValueError):
        model_server.RecordingFront("http://192.0.2.10:8080", "a", "b", tmp_path / "c.jsonl")


def test_read_back_refuses_an_application_that_is_not_on_loopback_and_reads_values_from_the_manifest():
    with pytest.raises(cores.CoreError):
        cores.Twenty({"base_url": "https://crm.example.invalid", "credentials": {}})
    m = {"seed": {"twenty": {"lead_person_id": "p-1"}}}
    assert cores.resolve(["$seed.twenty.lead_person_id", [["x", "=", "$seed.twenty.lead_person_id"]]], m) == ["p-1", [["x", "=", "p-1"]]]
    with pytest.raises(cores.CoreError):
        cores.resolve("$seed.nothing", m)
    snap = cores.snapshot([{"id": "n", "core": "twenty", "probe": "notes_for_person", "args": ["$seed.twenty.lead_person_id"]}], {}, m)
    assert snap["n"].startswith("error:")                                       # an unreadable count is recorded, never zero


def test_the_suite_is_found_only_through_a_public_bootstrap_and_a_manifest_with_the_five_cores(tmp_path):
    (tmp_path / "deploy" / "apps").mkdir(parents=True)
    assert suite.bootstrap_command(tmp_path, "", "isuite-f-1", tmp_path / "s") is None
    (tmp_path / "deploy" / "apps" / "bootstrap.sh").write_text("#!/bin/sh\n")
    argv, how = suite.bootstrap_command(tmp_path, "", "isuite-f-1", tmp_path / "s")
    assert how == "deploy/apps/bootstrap.sh" and argv[-6:] == ["--profile", "workflows", "--project", "isuite-f-1", "--state-dir", str(tmp_path / "s")]
    bad = suite.manifest_problems({"apps": {"twenty": {"base_url": "https://x.example.invalid", "credentials": {"api_key": "k"}}}})
    assert any("twenty.base_url" in b for b in bad) and any("no erpnext" in b for b in bad) and any("no seed" in b for b in bad)
    with pytest.raises(suite.SuiteError):
        suite.Suite(tmp_path, tmp_path, "someone-elses-stack", 41000)


def test_the_mcp_client_speaks_newline_delimited_json_rpc(tmp_path):
    server = tmp_path / "srv.py"
    server.write_text(textwrap.dedent("""
        import json, sys
        for line in sys.stdin:
            m = json.loads(line)
            if "id" not in m: continue
            if m["method"] == "initialize": r = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "t", "version": "1"}}
            elif m["method"] == "tools/list": r = {"tools": [{"name": "projects_list"}]}
            else: r = {"content": [{"type": "text", "text": "[]"}], "isError": False}
            print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)
    """))
    out = mcp_stdio.exercise(sys.executable, [str(server)], {"PATH": ""}, tmp_path / "err.txt")
    assert out["tools"] == ["projects_list"] and out["call"] == {"tool": "projects_list", "isError": False, "content_chars": 2}


def test_the_store_build_runs_only_under_a_scratch_bundle_id():
    bid = platforms.new_store_bundle_id()
    assert bid.startswith(platforms.SCRATCH_PREFIX) and bid.count(".") == 3 and bid != platforms.new_store_bundle_id()
    env = platforms.base_env(Path("/nonexistent-home"))
    assert env["REDEVOPS_SECRETS_NO_KEYRING"] == "1" and env["HOME"] == "/nonexistent-home"      # never the login Keychain


def test_the_public_suite_manifest_is_read_with_its_secrets_as_references(tmp_path):
    keys = tmp_path / "keys.env"
    keys.write_text("TWENTY_API_KEY=old\nTWENTY_API_KEY=tw-synthetic\nLISTMONK_API_TOKEN=lm-synthetic\n")
    tenant = tmp_path / "tenant.json"
    tenant.write_text(json.dumps({"accounts": [
        {"key": "a", "contact": {"email": "a@a.example"}, "invoices": [{"ref": "INV-1", "days_ago": 45, "terms_days": 30, "lines": []}],
         "conversations": [{"ref": "c-urgent", "priority": "urgent"}]},
        {"key": "b", "contact": {"email": "b@b.example"}, "invoices": [{"ref": "INV-2", "days_ago": 5, "terms_days": 30,
         "lines": [{"qty": 1, "rate": 2400}], "payment": {"reference": "PAY-1", "amount": 2040, "days_ago": 2}}]},
        {"key": "c", "lead_only": True, "contact": {"email": "c@c.example"}}]}))
    doc = {"schema": "aos.suite-manifest/v1", "secrets": {"store": "file", "path": str(keys)}, "services": [
        {"id": "twenty", "kind": "core", "url": "http://127.0.0.1:41001", "tenant": {"person_ids": {"c": "p-c"}, "company_ids": {"a": "co-a"}},
         "connection": {"provider": "twenty", "fields": {"base_url": "http://127.0.0.1:41001", "api_key": {"ref": "TWENTY_API_KEY"}}}},
        {"id": "listmonk", "kind": "core", "connection": {"provider": "listmonk", "fields": {
            "base_url": "http://127.0.0.1:41002", "api_user": "journey", "api_token": {"ref": "LISTMONK_API_TOKEN"}}}},
        {"id": "erpnext", "kind": "core", "tenant": {"company": "Co", "sales_invoice_ids": {"INV-1": "SINV-1"}, "payment_entry_ids": {"PAY-1": "PE-1"},
                                                     "customers": {"a": "Cust A"}}},
        {"id": "chatwoot", "kind": "core", "tenant": {"conversation_ids": {"c-urgent": 7}}}]}
    m = suite.from_suite_manifest(doc, tenant)
    assert "tw-synthetic" not in json.dumps(m)                                   # references only, never a value
    assert cores._secret(m["apps"]["twenty"]["credentials"], "api_key") == "tw-synthetic"
    assert cores._secret(m["apps"]["listmonk"]["credentials"], "token") == "lm-synthetic"
    assert cores._secret(m["apps"]["listmonk"]["credentials"], "username") == "journey"
    assert m["seed"]["twenty"] == {"lead_person_id": "p-c", "lead_email": "c@c.example", "escalation_company_id": "co-a"}
    assert m["seed"]["erpnext"]["overdue_invoice"] == "SINV-1" and m["seed"]["erpnext"]["correction_payment_entry"] == "PE-1"
    assert m["seed"]["chatwoot"]["urgent_conversation_id"] == 7
    assert m["bank_payment"]["amount_on_statement"] == 2400 and m["bank_payment"]["reference"] == "PAY-1"
    d = tmp_path / "repo" / "deploy" / "apps"
    d.mkdir(parents=True)
    (d / "suite.sh").write_text("#!/bin/sh\n")
    argv, how = suite.bootstrap_command(tmp_path / "repo", "", "isuite-f-2", tmp_path / "s")
    assert how == "deploy/apps/suite.sh up" and argv[-4:] == ["--project", "isuite-f-2", "up", "workflows"]


# ── regressions of the review of #1184 at be690672: the gate never reports PASS unless what it names happened, and any doubt is a FAIL ──
# The probe_* tests are the review's confirmed probes P1-P7; the others cover the rest of its findings (F1-F18).

import hashlib  # noqa: E402
import http.server  # noqa: E402
import os  # noqa: E402
import plistlib  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import struct  # noqa: E402
import threading  # noqa: E402

import ui as ui_mod  # noqa: E402 - journey already imported it (no browser at import)

GR_SPEC = importlib.util.spec_from_file_location("gate_retention_ij", REPO / "packaging" / "acceptance" / "gate_retention.py")
gr = importlib.util.module_from_spec(GR_SPEC)
GR_SPEC.loader.exec_module(gr)

SEED = {"seed": {"twenty": {"lead_person_id": "p-1", "lead_email": "lead@leads.example.invalid"}}}
LEAD = journey.TEMPLATES[0]


def _quiet(monkeypatch):
    monkeypatch.setattr(journey, "SETTLE_S", 0)
    monkeypatch.setattr(journey.time, "sleep", lambda s: None)


def _team(tmp_path, **kw):
    a = argparse.Namespace(out=tmp_path / "team", repo=REPO, suite_build=False, suite_timeout=10, projects_image="", keep_suite=False, only=[])
    for k, v in kw.items():
        setattr(a, k, v)
    t = team_journey.TeamJourney(a)
    t.out.mkdir(parents=True)
    return t


_SOCKETS: list = []


def _socket_path() -> str:
    """A listening unix socket on this machine, under a short path (a socket path is limited to about 100 bytes)."""
    import socket as _s
    import tempfile
    import atexit
    d = tempfile.mkdtemp(prefix="isj", dir="/tmp")
    atexit.register(shutil.rmtree, d, True)
    path = os.path.join(d, "e.sock")
    srv = _s.socket(_s.AF_UNIX, _s.SOCK_STREAM)
    srv.bind(path)
    _SOCKETS.append((srv, d))
    return path


def _fake_bin(tmp_path, body: str) -> Path:
    b = tmp_path / "fakebin"
    b.mkdir(parents=True, exist_ok=True)
    (b / "docker").write_text("#!/bin/bash\n" + body)
    (b / "docker").chmod(0o755)
    return b


class _FakeSuite:
    project = "isuite-f-0badc0de"

    def down(self):
        return {"containers_left": 0, "volumes_left": 0, "keys_file_removed": True}


class _UI:
    """The UI's API surface the template steps use, without a browser."""

    def __init__(self, waiting=None, launch_error=None, api=None):
        self._waiting, self._launch_error, self._api = waiting, launch_error, api or {}

    def waiting_approvals(self):
        if isinstance(self._waiting, Exception):
            raise self._waiting
        return list(self._waiting or [])

    def launch_template(self, tpl, subject=""):
        if self._launch_error:
            raise self._launch_error
        return {"where": "workflows", "button": "Run", "title": tpl["title"]}

    def decide(self, match, decision, known):
        return {"decision": decision, "registered_state": "rejected" if decision == "reject" else "executed_verified"}

    def api(self, method, route, body=None):
        for k, v in self._api.items():
            if route.endswith(k):
                return v
        return {"status": 404, "json": None}


class _Cores(cores.Core):
    """Twenty and Chatwoot answering fixed counts, or failing to be read."""
    name = "twenty"

    def __init__(self, count=None):
        self.count = count

    def _read(self, *_):
        if self.count is None:
            raise cores.CoreError("twenty: URLError reaching http://127.0.0.1:1")
        return self.count

    notes_for_person = outgoing_to_contact = messages_to = _read


def _lead_journey(tmp_path, ui, count):
    j = _journey(tmp_path)
    j.ctx.update(ui=ui, manifest=SEED, cores={"twenty": _Cores(count), "chatwoot": _Cores(count)})
    for sid in ("lead-to-followup-launch", "lead-to-followup-approve"):
        j.steps[sid]["status"] = "pass"
    j.ctx["lead-to-followup:launch"] = {"before": {p["id"]: 3 for p in j._effects(LEAD)}, "known": []}
    return j


def test_probe_p1_keep_suite_makes_cleanup_fail(tmp_path):
    j = _journey(tmp_path, keep_suite=True)
    j.ctx["suite"] = _FakeSuite()
    assert not j.run_step("cleanup", j.s_cleanup)
    assert j.steps["cleanup"]["status"] == "fail" and "--keep-suite" in j.steps["cleanup"]["detail"]


def test_probe_p2_a_refusal_whose_effects_cannot_be_read_fails(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    j = _lead_journey(tmp_path, _UI(), None)                   # Twenty and Chatwoot down after the decision
    assert not j.run_step("lead-to-followup-refuse", lambda: j.s_tpl_refuse(LEAD))
    assert "could not be read" in j.steps["lead-to-followup-refuse"]["detail"]
    j = _lead_journey(tmp_path / "ok", _UI(), 3)               # the control: read, and unchanged
    assert j.run_step("lead-to-followup-refuse", lambda: j.s_tpl_refuse(LEAD))


def test_probe_p3_a_repeat_whose_launch_crashed_fails(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    j = _lead_journey(tmp_path, _UI(waiting=RuntimeError("browser crashed")), 3)
    assert not j.run_step("lead-to-followup-repeat", lambda: j.s_tpl_repeat(LEAD))
    j = _lead_journey(tmp_path / "b", _UI(launch_error=journey.UiError("GET /api/approvals answered 500")), 3)
    assert not j.run_step("lead-to-followup-repeat", lambda: j.s_tpl_repeat(LEAD))


def test_a_repeat_counts_as_not_offered_only_when_the_ui_says_so_and_the_api_agrees(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    said = journey.UiError("the preview for lead@leads.example.invalid does not allow a launch: already followed up")
    plan = {"can_launch": False, "template": "lead_followup", "subject": {"id": "p-1"}, "blocked": ["already proposed"]}
    agrees = {"/preview": {"status": 200, "json": plan}}
    j = _lead_journey(tmp_path, _UI(launch_error=said, api=agrees), 3)
    assert j.run_step("lead-to-followup-repeat", lambda: j.s_tpl_repeat(LEAD)), j.steps["lead-to-followup-repeat"]["detail"]
    disagrees = {"/preview": {"status": 200, "json": {"can_launch": True}},
                 "/candidates": {"status": 200, "json": {"candidates": [{"id": "p-1"}]}}}
    j = _lead_journey(tmp_path / "b", _UI(launch_error=said, api=disagrees), 3)
    assert not j.run_step("lead-to-followup-repeat", lambda: j.s_tpl_repeat(LEAD))


def test_a_launch_whose_effects_cannot_be_read_after_it_fails(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    j = _lead_journey(tmp_path, _UI(), 3)
    reads = iter([3, None])

    class Flaky(_Cores):
        def _read(self, *_):
            v = next(reads, None)
            if v is None:
                raise cores.CoreError("down")
            return v
        notes_for_person = outgoing_to_contact = messages_to = _read
    j.ctx["cores"] = {"twenty": Flaky(), "chatwoot": Flaky()}
    monkeypatch.setattr(j, "_launch_and_wait", lambda tpl: {"approval": "a1", "known": [], "where": "workflows", "button": "Run"})
    assert not j.run_step("lead-to-followup-launch", lambda: j.s_tpl_launch(LEAD))


def _store_record(tmp_path, name, **change):
    need = journey.Journey.OS_STORE_CHECKS["macos-dmg"]
    d = tmp_path / "records"
    d.mkdir(exist_ok=True)
    (d / "shot.png").write_bytes(b"a screenshot")
    rec = {"schema": journey.Journey.OS_STORE_SCHEMA, "scratch_system": True, "system": "a scratch macOS user", "platform": "macos-dmg",
           "installer_sha256": "ab" * 32, "checks": {c: {"pass": True, "evidence": ["shot.png"]} for c in need}}
    rec.update(change)
    f = d / f"{name}.json"
    f.write_text(json.dumps(rec))
    j = _journey(tmp_path / name, os_store_record=str(f))
    j.steps["install"]["status"] = "pass"
    j.ctx["inst"] = argparse.Namespace(installer_sha256="ab" * 32)
    return j


def test_probe_p4_the_os_store_record_is_structured_bound_and_hashed(tmp_path):
    need = journey.Journey.OS_STORE_CHECKS["macos-dmg"]
    (tmp_path / "outside.png").write_bytes(b"x")
    for name, change in (("vm-substring", {"scratch_system": None, "system": "the owner's own Mac (not a VM)"}),
                         ("another-build", {"installer_sha256": "cd" * 32}),
                         ("no-such-file", {"checks": {c: {"pass": True, "evidence": ["does-not-exist.png"]} for c in need}}),
                         ("outside-the-record", {"checks": {c: {"pass": True, "evidence": ["../outside.png"]} for c in need}}),
                         ("another-platform", {"platform": "linux-deb"})):
        j = _store_record(tmp_path, name, **change)
        assert not j.run_step("os-store", j.s_os_store), name
    j = _store_record(tmp_path, "good")
    assert j.run_step("os-store", j.s_os_store), j.steps["os-store"]["detail"]
    assert j.doc["os_store_record"]["evidence_sha256"] == {"shot.png": hashlib.sha256(b"a screenshot").hexdigest()}
    assert len(j.doc["os_store_record"]["record_sha256"]) == 64


_ADHOC = ("Executable=/x/Contents/MacOS/app\nIdentifier=app-1\nCodeDirectory v=20400 flags=0x20002(adhoc,linker-signed)\n"
          "CDHash=3ff30cf494d8c598415229da64d75172cd88eca6\nSignature=adhoc\nInfo.plist=not bound\nTeamIdentifier=not set\n")
_DEVID = ("Executable=/x/Contents/MacOS/app\nIdentifier=io.redevops.app\nCodeDirectory v=20500 flags=0x10000(runtime)\n"
          "CDHash=0123456789abcdef0123456789abcdef01234567\nSignature size=9058\n"
          "Authority=Developer ID Application: Example Org (Q8A92DM4T7)\nAuthority=Developer ID Certification Authority\n"
          "Authority=Apple Root CA\nTimestamp=29 Dec 2026 at 10:00:00\nTeamIdentifier=Q8A92DM4T7\n")


def _dmg_record(tmp_path, name, display, checks, monkeypatch):
    """A macos-dmg journey whose installed app codesign -dvvv shows ``display`` (an (exit, text) pair, or an exception)."""
    j = _store_record(tmp_path, name, checks=checks)
    app = tmp_path / name / "Applications" / "x.app"
    app.mkdir(parents=True)
    j.ctx["inst"] = argparse.Namespace(installer_sha256="ab" * 32, app_dir=app)

    def show(_app):
        if isinstance(display, Exception):
            raise display
        return display
    monkeypatch.setattr(j, "_codesign_display", show)
    return j


def _checks(passed, failed=()):
    return {**{c: {"pass": True, "evidence": ["shot.png"]} for c in passed}, **{c: {"pass": False, "evidence": ["shot.png"]} for c in failed}}


def test_os_store_1_4_on_an_ad_hoc_dmg_is_recorded_not_required_and_a_recorded_fail_does_not_fail_the_step(tmp_path, monkeypatch):
    j = _dmg_record(tmp_path, "adhoc", (0, _ADHOC), _checks(["1.1", "1.2", "1.3", "10.1"], failed=["1.4"]), monkeypatch)
    assert j.run_step("os-store", j.s_os_store), j.steps["os-store"]["detail"]
    rec = j.doc["os_store_record"]
    assert rec["needed"] == ["1.1", "1.2", "1.3", "10.1"]
    sig = rec["required_because"]["signature"]
    assert (sig["kind"], sig["team_id"], sig["cdhash"]) == ("adhoc", "not set", "3ff30cf494d8c598415229da64d75172cd88eca6")
    assert rec["recorded_not_required"]["1.4"]["status"] == "recorded, not required"
    assert rec["recorded_not_required"]["1.4"]["pass"] is False
    assert "1.4 recorded, not required" in j.steps["os-store"]["detail"]
    # ad hoc still requires the other four: a failed 1.2 fails the step
    j = _dmg_record(tmp_path, "adhoc-1.2", (0, _ADHOC), _checks(["1.1", "1.3", "10.1"], failed=["1.2", "1.4"]), monkeypatch)
    assert not j.run_step("os-store", j.s_os_store)
    assert "failed: 1.2" in j.steps["os-store"]["detail"] and "1.4" not in j.steps["os-store"]["detail"]


def test_os_store_1_4_is_required_on_a_developer_id_signed_dmg(tmp_path, monkeypatch):
    j = _dmg_record(tmp_path, "devid-fail", (0, _DEVID), _checks(["1.1", "1.2", "1.3", "10.1"], failed=["1.4"]), monkeypatch)
    assert not j.run_step("os-store", j.s_os_store)
    assert "failed: 1.4" in j.steps["os-store"]["detail"]
    rec = j.doc["os_store_record"]
    assert rec["needed"] == ["1.1", "1.2", "1.3", "1.4", "10.1"] and rec["recorded_not_required"] == {}
    sig = rec["required_because"]["signature"]
    assert (sig["kind"], sig["team_id"], sig["cdhash"]) == ("developer-id", "Q8A92DM4T7", "0123456789abcdef0123456789abcdef01234567")
    j = _dmg_record(tmp_path, "devid-missing", (0, _DEVID), _checks(["1.1", "1.2", "1.3", "10.1"]), monkeypatch)
    assert not j.run_step("os-store", j.s_os_store)
    assert "not recorded: 1.4" in j.steps["os-store"]["detail"]
    j = _dmg_record(tmp_path, "devid-pass", (0, _DEVID), _checks(["1.1", "1.2", "1.3", "1.4", "10.1"]), monkeypatch)
    assert j.run_step("os-store", j.s_os_store), j.steps["os-store"]["detail"]


@pytest.mark.parametrize("display", [
    (1, "x.app: code object is not signed at all\n"),                                   # unsigned / unreadable
    OSError("codesign not found"),                                                       # codesign could not run
    (0, _DEVID.replace("TeamIdentifier=Q8A92DM4T7", "TeamIdentifier=ZZZZZZZZZZ")),      # Developer ID, another team
    (0, _DEVID.replace("(Q8A92DM4T7)", "(ZZZZZZZZZZ)")),                                # another team's leaf
    (0, _DEVID.replace("Authority=Developer ID Certification Authority\n", "")),        # an incomplete chain
    (0, _DEVID.replace("Developer ID Application", "Apple Development")),               # a development certificate
    (0, _ADHOC.replace("TeamIdentifier=not set", "TeamIdentifier=Q8A92DM4T7")),         # ad hoc with a team id: not plain ad hoc
    (0, _ADHOC.replace("CDHash=3ff30cf494d8c598415229da64d75172cd88eca6\n", "")),      # no cdhash
    (0, ""),                                                                           # nothing printed
], ids=["unsigned", "no-codesign", "other-team-id", "other-team-leaf", "short-chain", "apple-development", "adhoc-with-team", "no-cdhash", "empty"])
def test_os_store_1_4_is_required_when_the_signature_is_unreadable_or_anything_else(tmp_path, monkeypatch, display):
    j = _dmg_record(tmp_path, "other", display, _checks(["1.1", "1.2", "1.3", "10.1"], failed=["1.4"]), monkeypatch)
    assert not j.run_step("os-store", j.s_os_store)
    assert "failed: 1.4" in j.steps["os-store"]["detail"]
    assert j.doc["os_store_record"]["required_because"]["signature"]["kind"] == "unknown"
    assert "fail closed" in j.doc["os_store_record"]["required_because"]["basis"]


def test_os_store_1_4_is_required_when_the_installed_app_is_not_known(tmp_path):
    j = _store_record(tmp_path, "no-app", checks=_checks(["1.1", "1.2", "1.3", "10.1"], failed=["1.4"]))
    assert not j.run_step("os-store", j.s_os_store)                                     # ctx["inst"] has no app_dir
    assert "failed: 1.4" in j.steps["os-store"]["detail"]


def test_os_store_lists_of_the_other_platforms_are_unchanged_and_1_4_names_the_signed_build():
    assert journey.Journey.OS_STORE_CHECKS == {
        "macos-dmg": ["1.1", "1.2", "1.3", "1.4", "10.1"], "macos-store": ["2.1", "10.1"],
        "linux-deb": ["4.1", "4.2", "4.3", "4.4", "7.1", "7.2", "9.1", "9.2", "10.1"], "linux-snap": ["8.1", "8.2", "8.3", "9.1", "9.2", "10.1"],
        "windows-msi": ["3.1", "3.2", "3.3", "3.4", "10.1"], "windows-nsis": ["3.1", "3.2", "3.3", "3.4", "10.1"]}
    assert journey.Journey.OS_STORE_CHECK_TEXT["1.4"] == \
        "DMG (Developer ID-signed): a copy re-signed with the same Developer ID reads the key back with no access prompt"


@pytest.mark.skipif(sys.platform != "darwin" or not Path("/usr/bin/codesign").exists(), reason="needs macOS codesign")
def test_os_store_reads_a_real_ad_hoc_signature(tmp_path):
    import subprocess
    app = tmp_path / "x.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    exe = app / "Contents" / "MacOS" / "x"
    shutil.copyfile("/usr/bin/true", exe)
    exe.chmod(0o755)
    plistlib.dump({"CFBundleIdentifier": "io.example.x", "CFBundleExecutable": "x", "CFBundlePackageType": "APPL"},
                  (app / "Contents" / "Info.plist").open("wb"))
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(app)], check=True, capture_output=True)
    j = _journey(tmp_path / "j")
    j.ctx["inst"] = argparse.Namespace(installer_sha256="ab" * 32, app_dir=app)
    need, why = j._os_store_need()
    assert why["signature"]["kind"] == "adhoc" and len(why["signature"]["cdhash"]) == 40
    assert need == ["1.1", "1.2", "1.3", "10.1"]


class _TeamCalls(team_journey.TeamJourney):
    """The team gate against scripted server answers: the decision route's answer, each credential's view of the request."""
    view_status = {"operator": 200, "admin": 200, "approver": 200}
    decision = {"status": 403, "json": {"detail": {"error": "refused", "detail": "the person who proposed this cannot decide it: another person must "
                                                                                    "(separation of duties)"}}}
    state_after = "pending"
    erp_now = {"original-cancelled": 0, "amendment-submitted": 0}
    decided = False

    def call(self, who, method, route, body=None):
        if method == "GET" and route.startswith("/api/writes/"):
            st = self.view_status.get(who, 200)
            state = self.state_after if self.decided else "pending"
            return {"status": st, "json": {"state": state, "digest": "d" * 64} if st == 200 else {"detail": {"error": "refused"}}}
        if method == "GET" and route.startswith("/api/workflows/runs/"):
            return {"status": 200, "json": {"stages": [{"request_id": "r1", "state": "waiting_approval" if self.state_after == "pending" else "running"}]}}
        if route.endswith("/decision"):
            self.decided = True
            return self.decision
        raise AssertionError(route)

    def erp(self):
        return dict(self.erp_now)


def _team_refusal(tmp_path, monkeypatch, name, **attrs):
    _quiet(monkeypatch)
    monkeypatch.setattr(team_journey.time, "sleep", lambda s: None)
    a = argparse.Namespace(out=tmp_path / name, repo=REPO, suite_build=False, suite_timeout=10, projects_image="", keep_suite=False, only=[])
    t = type("T", (_TeamCalls,), attrs)(a)
    t.out.mkdir(parents=True)
    t.steps["correction-launch"]["status"] = "pass"
    t.ctx.update(request="r1", run={"run_id": "run-1"}, before={"original-cancelled": 0, "amendment-submitted": 0})
    return t.run_step("correction-launcher-refused", t.s_correction_launcher_refused), t


def test_probe_p5_a_team_refusal_counts_only_for_separation_of_duties(tmp_path, monkeypatch):
    wrong = {
        "digest-409-and-no-view": {"view_status": {"operator": 403, "admin": 403, "approver": 200},
                                   "decision": {"status": 409, "json": {"detail": {"error": "conflict", "detail": "the digest is not this request's"}}},
                                   "erp_now": {"original-cancelled": "error: erpnext down", "amendment-submitted": "error: erpnext down"}},
        "digest-409": {"decision": {"status": 409, "json": {"detail": {"error": "conflict", "detail": "the digest is not this request's"}}}},
        "no-right-to-decide": {"decision": {"status": 403, "json": {"detail": {"error": "refused", "detail": "deciding needs an approver credential"}}}},
        "sod-but-erpnext-unreadable": {"erp_now": {"original-cancelled": "error: down", "amendment-submitted": "error: down"}},
        "sod-but-no-longer-waiting": {"state_after": "deciding"},
    }
    for name, attrs in wrong.items():
        ok, t = _team_refusal(tmp_path, monkeypatch, name, **attrs)
        assert not ok, (name, t.steps["correction-launcher-refused"]["detail"])
    ok, t = _team_refusal(tmp_path, monkeypatch, "separation-of-duties")
    assert ok, t.steps["correction-launcher-refused"]["detail"]


def test_probe_p6_team_keep_suite_makes_cleanup_fail(tmp_path):
    t = _team(tmp_path, keep_suite=True)
    t.ctx["suite"] = _FakeSuite()
    assert not t.run_step("cleanup", t.s_cleanup)


def test_probe_p7_the_team_gate_names_the_projects_image_it_ran_in_tested_json(tmp_path):
    img = "e" * 64
    bin_ = _fake_bin(tmp_path, f'''case "$1" in
  ps) echo c0ffee ;;
  inspect) printf 'sha256:%s\\tghcr.io/redevops-io/redevops-projects@sha256:%s\\n' "${{IMG:-{img}}}" "${{IMG:-{img}}}" ;;
  image) echo '["ghcr.io/redevops-io/redevops-projects@sha256:{img}"]' ;;
esac
''')
    t = _team(tmp_path)
    t.ctx["suite"] = argparse.Namespace(project="isuite-ft-0badc0de", env={"PATH": f"{bin_}:/usr/bin:/bin"})
    t._bind_image()
    tested = json.loads((t.out / "tested.json").read_text())
    assert tested["sha256"] == img and tested["artifact"].endswith(img) and t.doc["projects_image_sha256"] == img
    t.ctx["suite"].env["IMG"] = "f" * 64                       # a restart onto other bytes
    with pytest.raises(journey.StepFailed):
        t._bind_image()


def test_a_run_on_a_suite_it_did_not_start_through_the_public_bootstrap_is_never_a_pass(tmp_path):
    apps = {c: {"base_url": "http://127.0.0.1:41001", "credentials": {"api_key": "k"}} for c in cores.REQUIRED_CORES}
    m = tmp_path / "manifest.json"
    m.write_text(json.dumps({"apps": apps, "seed": {"twenty": {"lead_person_id": "p"}}}))
    j = _journey(tmp_path, suite_manifest=str(m))
    j.doc.update(qualifying=True, non_qualifying=[])          # whatever the checkout: only the given manifest is judged here
    assert j.run_step("suite-up", j.s_suite_up)
    for s in j.steps.values():
        s["status"] = "pass"
    j.write()
    doc = json.loads((j.out / "journey.json").read_text())
    assert doc["verdict"] == "REHEARSAL" and doc["qualifying"] is False and journey.exit_code(doc["verdict"]) == 4
    gate = GATES["integrated-journey-macos-dmg"]
    rows = gr.judge_gate(gate, j.out / "journey.json", gate["variant"])
    assert {"verdict", "qualifying", "suite.given_manifest", "suite.bootstrap"} <= {r["check"] for r in rows}
    j2 = _journey(tmp_path / "cmd", suite_cmd="true")
    j2.doc.update(qualifying=True, non_qualifying=[])
    j2.non_qualifying("--suite-cmd")
    for s in j2.steps.values():
        s["status"] = "pass"
    j2.write()
    assert json.loads((j2.out / "journey.json").read_text())["verdict"] == "REHEARSAL"


def test_a_checkout_that_is_not_its_commit_cannot_qualify(tmp_path, monkeypatch):
    monkeypatch.delenv("JOURNEY_REPO_COMMIT", raising=False)
    monkeypatch.setenv("JOURNEY_REPO_FROM_ARCHIVE", "1")
    assert journey.repo_identity(tmp_path, archive_ok=True)["repo_commit"] == ""
    monkeypatch.setenv("JOURNEY_REPO_COMMIT", "a" * 40)
    monkeypatch.setenv("JOURNEY_REPO_DIRTY", "0")
    assert journey.repo_identity(tmp_path, archive_ok=True) == {"repo_commit": "a" * 40, "repo_dirty": False,
                                                               "repo_commit_from": "JOURNEY_REPO_COMMIT (an archive of that commit)"}
    monkeypatch.setattr(journey, "HARNESS_ROOT", tmp_path)       # the harness runs from the same copy (as in the Linux VM)
    j = _journey(tmp_path / "j", repo=tmp_path, platform="linux-deb")
    assert j.doc["qualifying"] is True
    monkeypatch.setenv("JOURNEY_REPO_DIRTY", "1")
    assert _journey(tmp_path / "k", repo=tmp_path, platform="linux-deb").doc["qualifying"] is False


class _Model(http.server.BaseHTTPRequestHandler):
    """An OpenAI-compatible server on loopback whose answer is set per test (``answer``): a language model, or an echo pretending."""
    answer = "Paris."
    owned_by = "local"

    def log_message(self, *a):
        pass

    def _json(self, doc):
        raw = json.dumps(doc).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        self._json({"object": "list", "data": [{"id": "small-model", "owned_by": self.owned_by}]})

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        q = next((m["content"] for m in body.get("messages") or [] if m.get("role") == "user"), "")
        text = self.answer.format(q=q)
        self._json({"model": "small-model", "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
                    "usage": {"prompt_tokens": 9, "completion_tokens": len(text.split()) or 1}})


def _serve(answer, owned_by="local"):
    h = type("H", (_Model,), {"answer": answer, "owned_by": owned_by})
    srv = model_server._Threaded(("127.0.0.1", 0), h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"


def test_the_url_model_kind_is_a_language_model_only_if_it_answers_like_one(tmp_path):
    b = model_server.ModelEndpoint("builtin", "", tmp_path / "b", "m")
    try:                                                         # the builtin server, passed as a url, is refused
        with pytest.raises(RuntimeError):
            model_server.ModelEndpoint("url", b.backend["upstream"] + "/v1", tmp_path / "u", "m")
    finally:
        b.stop()
    for answer, want in (("Noted: {q}", False), ("I am a helpful assistant.", False), ("Paris.", True)):
        srv, url = _serve(answer)
        try:
            j = _journey(tmp_path / f"j{len(answer)}", model_server="url", model_path=url)
            ok = j.run_step("model-server", j.s_model_server)
            assert ok is want and j.doc["model_server"]["is_language_model"] is want, (answer, j.steps["model-server"]["detail"])
            j.ctx["model"].stop()
        finally:
            srv.shutdown()


def test_a_builtin_model_run_is_a_rehearsal_never_a_pass(tmp_path):
    j = _journey(tmp_path, model_server="builtin")
    j.doc.update(qualifying=True, non_qualifying=[])
    assert j.run_step("model-server", j.s_model_server)
    j.ctx["model"].stop()
    assert j.doc["model_server"]["is_language_model"] is False and j.doc["qualifying"] is False


def test_the_store_container_is_this_runs_own_under_the_accounts_real_home(tmp_path, monkeypatch):
    import pwd
    monkeypatch.setenv("HOME", str(tmp_path))                  # a scratch HOME does not move where the system puts the container
    bid = platforms.new_store_bundle_id()
    assert platforms.store_container(bid) == Path(pwd.getpwuid(os.getuid()).pw_dir) / "Library" / "Containers" / bid
    for bad in ("io.redevops.agentic-apps.r0prime.mas", "io.redevops.agentic-apps", platforms.STORE_BUNDLE_PREFIX, "io.redevops.sandboxspike.uicheck",
                platforms.STORE_BUNDLE_PREFIX + "../x1234567"):
        with pytest.raises(platforms.PlatformError):
            platforms.store_container(bad)


def test_uninstall_fails_when_the_store_copys_scratch_container_is_left(tmp_path, monkeypatch):
    j = _journey(tmp_path, platform="macos-store")
    j.steps["install"]["status"] = "pass"
    j.ctx["inst"] = argparse.Namespace()
    monkeypatch.setattr(journey.platforms, "uninstall", lambda inst, work: {"app_left": False, "running_after_removal": [], "scratch_container_left": True})
    assert not j.run_step("uninstall", j.s_uninstall)
    monkeypatch.setattr(journey.platforms, "uninstall", lambda inst, work: {"app_left": False, "running_after_removal": [], "scratch_container_left": False})
    assert j.run_step("uninstall", j.s_uninstall)


def _macho(code: bytes, signature: bytes, linkedit: int) -> bytes:
    """A 64-bit Mach-O image: header, __LINKEDIT, LC_CODE_SIGNATURE, the code, the signature."""
    seg = struct.pack("<II16sQQQQiiII", 0x19, 72, b"__LINKEDIT", 0, linkedit, 0, linkedit, 1, 1, 0, 0)
    lc = struct.pack("<IIII", 0x1D, 16, 32 + 72 + 16 + len(code), len(signature))
    return struct.pack("<IiiIIIII", 0xFEEDFACF, 0x100000C, 0, 2, 2, 72 + 16, 0, 0) + seg + lc + code + signature


def _app(root: Path, bundle_id: str, main: bytes, sidecar: bytes, extra=None) -> Path:
    app = root / "rAIls Apps.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Resources").mkdir()
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "rails-apps", "CFBundleIdentifier": bundle_id,
                                                                    "CFBundleShortVersionString": "0.1.12", **(extra or {})}))
    (app / "Contents" / "MacOS" / "rails-apps").write_bytes(main)
    (app / "Contents" / "MacOS" / "redevops-sidecar").write_bytes(sidecar)
    (app / "Contents" / "Resources" / "notes.txt").write_text("synthetic")
    return app


def test_the_store_copy_that_runs_is_the_given_app_with_only_the_listed_changes(tmp_path):
    code = b"\x90" * 64
    a = _macho(code, b"S" * 32, 48)
    assert platforms.macho_digest_without_signature_bytes(a) == platforms.macho_digest_without_signature_bytes(_macho(code, b"T" * 80, 96))
    assert platforms.macho_digest_without_signature_bytes(a) != platforms.macho_digest_without_signature_bytes(_macho(b"\x91" + code[1:], b"S" * 32, 48))
    host = tmp_path / "sandbox-check-host"
    host.write_bytes(_macho(b"\x77" * 32, b"H" * 16, 16))                                       # the host this run compiled
    bid = platforms.new_store_bundle_id()
    given = _app(tmp_path / "given", "io.redevops.agentic-apps.r0prime.mas", b"launcher", a)
    ran = _app(tmp_path / "ran", bid, _macho(b"\x77" * 32, b"I" * 40, 40), _macho(code, b"T" * 80, 96))
    (ran / "Contents" / "_CodeSignature").mkdir()
    (ran / "Contents" / "_CodeSignature" / "CodeResources").write_text("adhoc")
    r = platforms.compare_store_copy(given, ran, bundle_id=bid, host=host)
    assert not (r["unexplained"] or r["missing"] or r["extra"]), r
    assert r["changed"] == {"Contents/Info.plist": "info-plist", "Contents/MacOS/rails-apps": "main-executable",
                            "Contents/MacOS/redevops-sidecar": "re-signed", "Contents/_CodeSignature/CodeResources": "signature"}
    (ran / "Contents" / "Resources" / "notes.txt").write_text("changed")                         # any other change is unexplained
    (ran / "Contents" / "MacOS" / "redevops-sidecar").write_bytes(_macho(b"\x91" + code[1:], b"T" * 80, 96))
    r = platforms.compare_store_copy(given, ran, bundle_id=bid, host=host)
    assert r["unexplained"] == ["Contents/MacOS/redevops-sidecar", "Contents/Resources/notes.txt"]
    other = _app(tmp_path / "other", bid, b"sandbox check host", a, extra={"LSMinimumSystemVersion": "99"})
    assert "Contents/Info.plist" in platforms.compare_store_copy(given, other, bundle_id=bid, host=host)["unexplained"]  # another key


def test_the_store_build_is_the_one_its_app_digest_file_names(tmp_path):
    app = _app(tmp_path, "io.redevops.agentic-apps.r0prime.mas", b"launcher", b"sidecar")
    with pytest.raises(platforms.PlatformError):
        platforms.app_digest_binding(app, "1" * 64)                                              # no APP-DIGEST.txt beside it
    (tmp_path / "APP-DIGEST.txt").write_text("2" * 64 + "\n")
    with pytest.raises(platforms.PlatformError):
        platforms.app_digest_binding(app, "1" * 64)
    assert platforms.app_digest_binding(app, "2" * 64)["app_digest_matches"] is True


def test_a_compose_project_that_already_has_resources_is_refused_and_names_are_random(tmp_path):
    assert suite.new_project("isuite-f") != suite.new_project("isuite-f") and re.fullmatch(r"isuite-f-[0-9a-f]{8}", suite.new_project("isuite-f"))
    bin_ = _fake_bin(tmp_path, 'case "$1" in ps) echo abc123 ;; *) exit 0 ;; esac\n')
    s = suite.Suite(REPO, tmp_path / "ev", "isuite-f-0badc0de", 41000, env={"PATH": f"{bin_}:/usr/bin:/bin"}, state=tmp_path / "state" / "suite-state")
    with pytest.raises(suite.SuiteError, match="already has 1 containers"):
        s.up(timeout=5)
    assert s.started is False                                    # so cleanup never removes what it did not create
    bin2 = _fake_bin(tmp_path / "b", "exit 1\n")
    with pytest.raises(suite.SuiteError):                       # resources that cannot be listed are never taken to be none
        suite.project_resources("isuite-f-0badc0de", {"PATH": f"{bin2}:/usr/bin:/bin"})


def test_the_private_image_check_runs_with_placeholders_for_the_generated_settings(tmp_path):
    repo = tmp_path / "repo"
    (repo / "deploy" / "apps").mkdir(parents=True)
    (repo / "deploy" / "apps" / "compose.yml").write_text("services:\n  a:\n    image: x\n    environment:\n      K: ${FOO_SECRET:?generated by the bootstrap}\n")
    bin_ = _fake_bin(tmp_path, '''[ -n "$FOO_SECRET" ] || { echo "required variable FOO_SECRET is missing a value" >&2; exit 1; }
if [ "$4" = config ]; then echo workflows; else echo '{"services": {"a": {"image": "ghcr.io/example/enterprise-thing:1"}}}'; fi
''')
    facts = suite.compose_facts(repo, {"PATH": f"{bin_}:/usr/bin:/bin"})
    assert facts["private_images"] == ["ghcr.io/example/enterprise-thing:1"] and facts["placeholders_for_config"] == 1
    with pytest.raises(suite.SuiteError):
        suite.compose_facts(repo, {"PATH": f"{_fake_bin(tmp_path / 'z', 'exit 1')}:/usr/bin:/bin"})


def test_the_store_words_the_credential_steps_require_are_the_sidecars_own():
    from agentic_os import desktop_credentials as dc
    assert journey.Journey.STORE_WORDS["other"] in dc.KEY_MISMATCH and journey.Journey.STORE_WORDS["none"] in dc.UNAVAILABLE


class _CredUI:
    def __init__(self, creds):
        self.creds = creds

    def api(self, method, route, body=None):
        if route == "/api/desktop":
            return {"status": 200, "json": {}}
        if method == "GET" and route == "/api/model-egress":
            return {"status": 200, "json": {"credentials": self.creds}}
        if method == "POST" and route == "/api/model-egress":
            return {"status": 403, "json": {"detail": {"error": "refused", "detail": "not now"}}}
        return {"status": 404, "json": None}


def _fail_closed(tmp_path, creds, name):
    j = _journey(tmp_path / name)
    j.ctx.update(ui=_CredUI(creds), model=argparse.Namespace(url="http://127.0.0.1:9/v1"), run=argparse.Namespace(alive=lambda: True),
                 app_key_provider="twenty")
    back = iter([False, True])
    j._restart_with = lambda label, mode: (None, None)
    j._model_key_used = lambda: {"right_key": next(back), "key_sent": False, "said": ""}
    j._app_check = lambda p: {"status": 503, "health": "error", "detail": "", "verified": ""} if j.ctx.get("_back") is None else {"health": "ok"}

    def after_back(label, mode):
        j.ctx["_back"] = True
        return None, None
    j._restart_with = lambda label, mode: after_back(label, mode) if label.endswith("-back") else (None, None)
    j.steps["credentials-round-trip"]["status"] = "pass"
    return j.run_step("credentials-other-key", j.s_credentials_other_key), j


def test_failing_closed_needs_the_apps_own_words_not_a_field_named_key(tmp_path):
    from agentic_os import desktop_credentials as dc
    ok, j = _fail_closed(tmp_path, {"store": "keychain", "key_saved": True, "credential_store": "x"}, "names-only")
    assert not ok and "not told why" in j.steps["credentials-other-key"]["detail"]
    ok, j = _fail_closed(tmp_path, {"available": False, "problem": "key_mismatch", "words": dc.KEY_MISMATCH}, "words")
    assert ok, j.steps["credentials-other-key"]["detail"]


def test_a_decision_counts_only_once_the_approval_settled_with_its_outcome(monkeypatch):
    monkeypatch.setattr(ui_mod.time, "sleep", lambda s: None)
    u = ui_mod.UI.__new__(ui_mod.UI)
    answers = iter([{"status": 200, "json": {"waiting": [{"id": "a1"}], "recent": []}},
                    {"status": 200, "json": {"waiting": [], "recent": [{"id": "a1", "state": "rejected"}]}}])
    u.api = lambda m, r, b=None: next(answers)
    assert u.decision_registered("a1", "reject", 60) == "rejected"
    u.api = lambda m, r, b=None: {"status": 200, "json": {"waiting": [], "recent": [{"id": "a1", "state": "executed_verified"}]}}
    with pytest.raises(ui_mod.UiError):
        u.decision_registered("a1", "reject", 0)               # approved, not rejected
    u.api = lambda m, r, b=None: {"status": 200, "json": {"waiting": [{"id": "a1"}], "recent": []}}
    with pytest.raises(ui_mod.UiError):
        u.decision_registered("a1", "approve", 0)              # a Reject that needed a confirmation leaves it waiting
    u.api = lambda m, r, b=None: {"status": 200, "json": {"waiting": [], "recent": [{"id": "a1", "state": "rejected"}]}}
    with pytest.raises(ui_mod.UiError):
        u.decision_registered("a1", "approve", 0)


def test_the_launch_code_never_reaches_a_log_or_the_evidence(tmp_path):
    log = tmp_path / "sidecar.log"
    log.write_bytes(b"listening\nopen http://127.0.0.1:41234/#lc=Ab_c-123XYZ\n")
    platforms.redact_log(log)
    assert b"Ab_c-123XYZ" not in log.read_bytes() and b"#lc=<redacted>" in log.read_bytes()

    class Page:
        url = "http://127.0.0.1:41234/#lc=Ab_c-123XYZ"

        def inner_text(self, _):
            return "x"

    class Shooting:
        page = Page()

        def shot(self, label):
            return "screens/x.png"
    j = _journey(tmp_path / "j")
    j.ctx["ui"] = Shooting()
    assert not j.run_step("model-server", lambda: 1 / 0)
    assert "Ab_c-123XYZ" not in json.dumps(j.steps["model-server"])


def test_every_evidence_file_is_hashed_into_journey_json(tmp_path):
    out = tmp_path / "out"
    (out / "model").mkdir(parents=True)
    (out / "screens").mkdir()
    (out / "model" / "calls.jsonl").write_text("{}\n")
    (out / "screens" / "01.png").write_bytes(b"png")
    (out / "journey.json").write_text("{}")
    h = journey.evidence_hashes(out)
    assert set(h) == {"model/calls.jsonl", "screens/01.png"} and h["screens/01.png"] == hashlib.sha256(b"png").hexdigest()


def test_the_public_harness_names_no_internal_document_or_workstream():
    words = ("REAL_STORE" + "_CHECKS", "integrated-suite " + "B", "workstream", "first_failures_by_" + "workstream")
    files = [*IJ.iterdir(), REPO / "docs" / "RELEASING.md", REPO / ".github" / "workflows" / "integrated-journey.yml"]
    for f in files:
        if f.is_file():
            text = f.read_text(encoding="utf-8")
            assert not [w for w in words if w in text], f


def test_the_suite_runs_docker_with_a_scratch_config_and_no_credential_helper(tmp_path):
    plugin = tmp_path / "plugins" / "docker-compose"
    plugin.parent.mkdir()
    plugin.write_text("#!/bin/sh\n")
    plugin.chmod(0o755)
    sock = _socket_path()
    bin_ = _fake_bin(tmp_path, f'''case "$1" in
  context) echo unix://{sock} ;;
  info) echo {plugin} ;;
  compose) [ -n "$DOCKER_CONFIG" ] && [ -L "$DOCKER_CONFIG/cli-plugins/docker-compose" ] && [ "$DOCKER_HOST" = unix://{sock} ] || exit 1 ;;
esac
''')
    env = suite.scratch_docker_env({"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(tmp_path)}, tmp_path / "private")
    cfg = json.loads((Path(env["DOCKER_CONFIG"]) / "config.json").read_text())
    assert cfg == {"auths": {}} and "credsStore" not in cfg and env["DOCKER_HOST"] == f"unix://{sock}"
    assert Path(env["DOCKER_CONFIG"]).parent == tmp_path / "private"
    with pytest.raises(suite.SuiteError):                       # compose that does not run with it is a failure, not a quiet fallback
        suite.scratch_docker_env({"PATH": f"{_fake_bin(tmp_path / 'z', 'exit 1')}:/usr/bin:/bin"}, tmp_path / "private2")


def test_the_suites_keys_are_kept_outside_the_evidence(tmp_path):
    s = suite.Suite(REPO, tmp_path / "ev", "isuite-f-0badc0de", 41000)
    try:
        assert not str(s.state.resolve()).startswith(str((tmp_path / "ev").resolve()))
    finally:
        shutil.rmtree(s.state.parent, ignore_errors=True)
    with pytest.raises(suite.SuiteError):
        suite.Suite(REPO, tmp_path / "ev", "isuite-f-0badc0de", 41000, state=tmp_path / "ev" / "suite-state")
    j = _journey(tmp_path / "j")
    j.ctx["suite"] = _FakeSuite()
    priv = j.private
    (priv / "agent-connect.json").write_text("{}")
    assert not str(priv.resolve()).startswith(str(j.out.resolve()))
    assert j.run_step("cleanup", j.s_cleanup) and not priv.exists()



# ── the delta review of e5753f83 (D1-D11) ─────────────────────────────────────────────────────────────────────────────────────────

def _mas_bundle():
    spec = importlib.util.spec_from_file_location("mas_bundle_ij", REPO / "packaging" / "macos" / "mas_bundle.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _helper(plist: bytes, code: bytes, signature: bytes) -> bytes:
    """A 64-bit Mach-O helper: __TEXT with an __info_plist section (the embedded Info.plist), __LINKEDIT, LC_CODE_SIGNATURE."""
    n = 152 + 72 + 16
    sect = 32 + n + len(code)
    sig = sect + len(plist)
    text = (struct.pack("<II16sQQQQiiII", 0x19, 152, b"__TEXT", 0, 0, 0, 0, 5, 5, 1, 0)
            + struct.pack("<16s16sQQIIIIIIII", b"__info_plist", b"__TEXT", 0, len(plist), sect, 0, 0, 0, 0, 0, 0, 0))
    le = struct.pack("<II16sQQQQiiII", 0x19, 72, b"__LINKEDIT", 0, len(signature), sig, len(signature), 1, 1, 0, 0)
    cs = struct.pack("<IIII", 0x1D, 16, sig, len(signature))
    return struct.pack("<IiiIIIII", 0xFEEDFACF, 0x100000C, 0, 2, 3, n, 0, 0) + text + le + cs + code + plist + signature


def _store_pair(tmp_path, bid):
    """A given Store app (with its MCP helper) and a correct copy of it under ``bid``, with the host this run compiled."""
    mb = _mas_bundle()
    code = b"\x90" * 64
    host = tmp_path / "sandbox-check-host"
    host.write_bytes(_macho(b"\x77" * 32, b"H" * 16, 16))
    given = _app(tmp_path / "given", "io.redevops.agentic-apps.r0prime.mas", b"launcher", _macho(code, b"S" * 32, 32))
    (given / "Contents" / "MacOS" / "rails-mcp").write_bytes(_helper(mb.helper_info_plist("io.redevops.agentic-apps.r0prime.mas"), b"\x92" * 48, b"S" * 16))
    ran = _app(tmp_path / "ran", bid, _macho(b"\x77" * 32, b"I" * 40, 40), _macho(code, b"T" * 80, 80))
    (ran / "Contents" / "MacOS" / "rails-mcp").write_bytes(_helper(mb.helper_info_plist(bid), b"\x92" * 48, b"T" * 40))
    (ran / "Contents" / "_CodeSignature").mkdir()
    (ran / "Contents" / "_CodeSignature" / "CodeResources").write_text("adhoc")
    return mb, host, given, ran


def _cmp(given, ran, bid, host, mb):
    return platforms.compare_store_copy(given, ran, bundle_id=bid, host=host, set_helper_id=mb.set_helper_bundle_id)


def test_delta_d1_the_mcp_helper_may_differ_only_by_its_embedded_bundle_id(tmp_path):
    """Probe N2c: the helper's code replaced wholesale was explained as "mcp-helper"; agent-mcp runs exactly that binary."""
    bid = platforms.new_store_bundle_id()
    mb, host, given, ran = _store_pair(tmp_path, bid)
    r = _cmp(given, ran, bid, host, mb)
    assert not (r["unexplained"] or r["missing"] or r["extra"]), r
    assert r["changed"]["Contents/MacOS/rails-mcp"] == "mcp-helper"
    helper = ran / "Contents" / "MacOS" / "rails-mcp"
    helper.write_bytes(_helper(mb.helper_info_plist(bid), b"\xcc" * 48, b"T" * 40))                 # other code, same embedded id
    assert "Contents/MacOS/rails-mcp" in _cmp(given, ran, bid, host, mb)["unexplained"]
    helper.write_bytes(_helper(mb.helper_info_plist(platforms.new_store_bundle_id()), b"\x92" * 48, b"T" * 40))  # another id
    assert "Contents/MacOS/rails-mcp" in _cmp(given, ran, bid, host, mb)["unexplained"]
    helper.write_bytes(_helper(mb.helper_info_plist(bid), b"\x92" * 48, b"T" * 40))
    assert "Contents/MacOS/rails-mcp" in platforms.compare_store_copy(given, ran, bundle_id=bid, host=host)["unexplained"]  # no way to rebuild it


def test_delta_d2_signature_files_only_where_codesign_writes_them(tmp_path):
    """Probe N2e: any file under any _CodeSignature/ folder was accepted."""
    bid = platforms.new_store_bundle_id()
    mb, host, given, ran = _store_pair(tmp_path, bid)
    (ran / "Contents" / "Resources" / "_CodeSignature").mkdir()
    (ran / "Contents" / "Resources" / "_CodeSignature" / "evil.py").write_text("import os\n")
    (ran / "Contents" / "_CodeSignature" / "evil.py").write_text("import os\n")
    r = _cmp(given, ran, bid, host, mb)
    assert {"Contents/Resources/_CodeSignature/evil.py", "Contents/_CodeSignature/evil.py"} <= set(r["extra"]), r["extra"]
    fw = "Contents/Frameworks/Example.framework/Versions/A"
    (given / fw / "Resources").mkdir(parents=True)
    (given / fw / "Resources" / "Info.plist").write_text("x")
    (ran / fw / "Resources").mkdir(parents=True)
    (ran / fw / "Resources" / "Info.plist").write_text("x")
    (ran / fw / "_CodeSignature").mkdir()
    (ran / fw / "_CodeSignature" / "CodeResources").write_text("adhoc")                       # a nested bundle the given app has
    r = _cmp(given, ran, bid, host, mb)
    assert r["changed"][f"{fw}/_CodeSignature/CodeResources"] == "signature" and f"{fw}/_CodeSignature/CodeResources" not in r["extra"]


def test_delta_d3_the_main_executable_is_the_host_this_run_compiled(tmp_path):
    """Probe N2g: the main executable could be any bytes."""
    bid = platforms.new_store_bundle_id()
    mb, host, given, ran = _store_pair(tmp_path, bid)
    main = ran / "Contents" / "MacOS" / "rails-apps"
    main.write_bytes(b"anything at all")
    assert "Contents/MacOS/rails-apps" in _cmp(given, ran, bid, host, mb)["unexplained"]
    main.write_bytes(_macho(b"\x78" * 32, b"I" * 40, 40))                                        # another program, re-signed
    assert "Contents/MacOS/rails-apps" in _cmp(given, ran, bid, host, mb)["unexplained"]
    main.write_bytes(_macho(b"\x77" * 32, b"I" * 40, 40))
    assert "Contents/MacOS/rails-apps" not in _cmp(given, ran, bid, host, mb)["unexplained"]
    assert "Contents/MacOS/rails-apps" in platforms.compare_store_copy(given, ran, bundle_id=bid, set_helper_id=mb.set_helper_bundle_id)["unexplained"]


def test_delta_d4_nothing_after_the_signature_and_no_mode_change(tmp_path):
    """Probes N2f and N2h: bytes appended after the code signature, and a setuid bit, were accepted."""
    bid = platforms.new_store_bundle_id()
    mb, host, given, ran = _store_pair(tmp_path, bid)
    side = ran / "Contents" / "MacOS" / "redevops-sidecar"
    good = side.read_bytes()
    side.write_bytes(good + b"\xcc" * 64)
    assert "Contents/MacOS/redevops-sidecar" in _cmp(given, ran, bid, host, mb)["unexplained"]
    side.write_bytes(good + b"\0" * 64)                                                         # zero padding is what codesign leaves
    assert "Contents/MacOS/redevops-sidecar" not in _cmp(given, ran, bid, host, mb)["unexplained"]
    notes = ran / "Contents" / "Resources" / "notes.txt"
    os.chmod(notes, 0o4755)
    assert "Contents/Resources/notes.txt" in _cmp(given, ran, bid, host, mb)["unexplained"]
    os.chmod(notes, 0o600)
    os.chmod(given / "Contents" / "Resources" / "notes.txt", 0o644)
    r = _cmp(given, ran, bid, host, mb)
    assert "Contents/Resources/notes.txt" in r["unexplained"] and r["modes"]["Contents/Resources/notes.txt"] == {"given": "0o644", "ran": "0o600"}


class _TeamOnlyUI:
    """The UI of an installed desktop build: the Workflows page draws the templates it offers and, since Projects UI v0.5.14 (audit B4-05),
    no card for the team-only one (``card_shown`` puts one back, which the step must refuse); the API answers are set per test."""

    def __init__(self, preview, launch, card_shown=False, any_card=True, listed=True):
        self.answers, self.sent = {"preview": preview, "runs": launch}, []
        self.card_shown, self.any_card, self.listed = card_shown, any_card, listed

        class _Card:
            def __init__(self, sel):
                self.sel, self.first = sel, self

            def inner_text(self):
                return "Needs a second approver \u2014 available on team deployments"

        class _Page:
            def locator(self, sel):
                return _Card(sel)

        self.page = _Page()

    def api(self, method, route, body=None):
        if route == "/api/workflows/templates":
            rows = [{"id": "payment_correction", "availability": "team_only"}] if self.listed else []    # the kernel id (templates.json kernel_id)
            return {"status": 200, "json": {"templates": rows}}
        if route.endswith("/preview"):
            return self.answers["preview"]
        if route == "/api/workflows/runs":
            self.sent.append(body)
            return self.answers["runs"]
        return {"status": 404, "json": None}

    def go(self, where):
        pass

    def _visible(self, loc, ms):
        return self.card_shown if "payment_correction" in loc.sel else self.any_card

    def shot(self, name):
        return "screens/team-only.png"


def _refusal(status, code, words):
    return {"status": status, "json": {"detail": {"error": code, "detail": words}}}


def test_delta_d5_the_team_only_step_needs_the_servers_own_team_only_refusal(tmp_path):
    """The desktop team-only step took any refusal of 400 or more of a launch sent with an all-zero digest: a digest mismatch, a 404
    or a 400 counted as "the API refuses a launch"."""
    from agentic_os.workflows import routes as wf_routes, runner as wf_runner
    assert journey.TEAM_ONLY_TITLE == wf_runner.TEAM_ONLY_TITLE and wf_routes._STATUS[journey.TEAM_ONLY_CODE] == journey.TEAM_ONLY_STATUS
    tpl = next(t for t in journey.TEMPLATES if t.get("scope") == "team")
    team_only = _refusal(403, "refused", f"{wf_runner.TEAM_ONLY_TITLE}. {wf_runner.TEAM_ONLY_WHY}")
    conflict = _refusal(409, "conflict", "what this workflow would do changed since it was shown: preview it again")
    cases = [
        ("team-only preview, digest-mismatch launch", team_only, conflict, False),
        ("not-found preview and launch", {"status": 404, "json": None}, {"status": 422, "json": None}, False),
        ("another refusal", _refusal(403, "refused", "deciding needs an approver credential"), _refusal(403, "refused", "no"), False),
        ("a preview with a plan", {"status": 200, "json": {"digest": "d" * 64, "can_launch": False}}, team_only, False),
        ("a preview with a plan and no digest", {"status": 200, "json": {"can_launch": False}}, team_only, False),
        ("the server's own team-only refusal of both", team_only, team_only, True),
    ]
    for name, pv, ln, ok in cases:
        j = _journey(tmp_path / name.replace(" ", "-"))
        ui = _TeamOnlyUI(pv, ln)
        j.ctx.update(ui=ui, manifest=SEED)
        j.steps["first-start"]["status"] = "pass"
        assert j.run_step(f"{tpl['id']}-team-only", lambda: j.s_tpl_team_only(tpl)) is ok, (name, j.steps[f"{tpl['id']}-team-only"]["detail"])
        if name == "a preview with a plan":
            assert ui.sent and ui.sent[0]["digest"] == "d" * 64, j.steps[f"{tpl['id']}-team-only"]   # a plan's real digest, never a made-up one


def test_the_installed_app_must_not_offer_the_team_only_template_and_the_server_must_still_refuse_it(tmp_path):
    """Projects UI v0.5.14 (audit B4-05): the installed app, one person, shows no card for a template that needs a second approver. The step
    passes only when the page drew its other templates, the team-only card is absent, the API lists it as team_only and the server
    refuses its preview and launch for that reason; a card shown, an empty page or a template the API does not list fails."""
    from agentic_os.workflows import runner as wf_runner
    tpl = next(t for t in journey.TEMPLATES if t.get("scope") == "team")
    team_only = _refusal(403, "refused", f"{wf_runner.TEAM_ONLY_TITLE}. {wf_runner.TEAM_ONLY_WHY}")
    for name, kw, ok in (("absent", {}, True), ("a card shown", {"card_shown": True}, False),
                         ("an empty page", {"any_card": False}, False), ("not listed", {"listed": False}, False)):
        j = _journey(tmp_path / name.replace(" ", "-"))
        j.ctx.update(ui=_TeamOnlyUI(team_only, team_only, **kw), manifest=SEED)
        j.steps["first-start"]["status"] = "pass"
        assert j.run_step(f"{tpl['id']}-team-only", lambda: j.s_tpl_team_only(tpl)) is ok, (name, j.steps[f"{tpl['id']}-team-only"]["detail"])


def test_delta_d6_the_team_run_qualifies_only_on_the_projects_image_compose_pins(tmp_path):
    pin = team_journey.compose_pin(REPO)
    assert re.fullmatch(r"ghcr\.io/redevops-io/redevops-projects@sha256:[0-9a-f]{64}", pin)
    for name, digests, pinned in (("pinned", [pin], True), ("other", ["ghcr.io/redevops-io/redevops-projects@sha256:" + "e" * 64], False),
                                  ("local", [], False)):
        bin_ = _fake_bin(tmp_path / name, f"""case "$1 $2" in
  "ps -q") echo c0ffee ;;
  "inspect --format") printf 'sha256:{"ab" * 32}\\tlocal/projects:dev\\n' ;;
  "image inspect") echo '{json.dumps(digests)}' ;;
esac
""")
        t = _team(tmp_path / name, projects_image="local/projects:dev")
        t.ctx["suite"] = argparse.Namespace(project="isuite-ft-0badc0de", env={"PATH": f"{bin_}:/usr/bin:/bin"})
        t._bind_image()
        img = t.doc["projects_image"]
        assert img["compose_pin"] == pin and img["is_compose_pin"] is pinned, (name, img)
        assert any("compose.yml pins" in w for w in t.doc["non_qualifying"]) is (not pinned), t.doc["non_qualifying"]


def test_delta_d8_the_suite_goes_only_to_a_local_engine(tmp_path):
    for host in ("ssh://user@example.invalid", "tcp://192.0.2.10:2375", "unix:///nonexistent/docker.sock"):
        with pytest.raises(suite.SuiteError):
            suite.scratch_docker_env({"PATH": "/usr/bin:/bin", "DOCKER_HOST": host}, tmp_path / "p")
    bin_ = _fake_bin(tmp_path / "ctx", 'case "$1" in context) exit 1 ;; esac\n')     # a context that cannot be read is no default
    with pytest.raises(suite.SuiteError):
        suite.scratch_docker_env({"PATH": f"{bin_}:/usr/bin:/bin"}, tmp_path / "p2")
    remote = _fake_bin(tmp_path / "remote", 'case "$1" in context) echo ssh://build@example.invalid ;; esac\n')
    with pytest.raises(suite.SuiteError):
        suite.scratch_docker_env({"PATH": f"{remote}:/usr/bin:/bin", "DOCKER_CONTEXT": "remote"}, tmp_path / "p3")
    sock = _socket_path()
    ok = _fake_bin(tmp_path / "ok", f'case "$1" in context) echo unix://{sock} ;; compose) [ -z "$DOCKER_CONTEXT" ] || exit 1 ;; esac\n')
    env = suite.scratch_docker_env({"PATH": f"{ok}:/usr/bin:/bin", "DOCKER_CONTEXT": "desktop-linux"}, tmp_path / "p4")
    assert env["DOCKER_HOST"] == f"unix://{sock}" and "DOCKER_CONTEXT" not in env


def _git_repo(root: Path, files: dict) -> Path:
    import subprocess
    root.mkdir(parents=True)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    g = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    subprocess.run(g[:3] + ["init", "-q"], check=True)
    subprocess.run(g + ["add", "-A"], check=True)
    subprocess.run(g + ["commit", "-q", "-m", "x"], check=True)
    return root


def test_delta_d9_untracked_files_and_the_harness_checkout_count(tmp_path, monkeypatch):
    monkeypatch.delenv("JOURNEY_REPO_COMMIT", raising=False)
    repo = _git_repo(tmp_path / "repo", {"a.txt": "a", ".gitignore": "ignored/\n"})
    monkeypatch.setattr(journey, "HARNESS_ROOT", repo)
    assert _journey(tmp_path / "j1", repo=repo).doc["qualifying"] is True
    (repo / "ignored").mkdir()
    (repo / "ignored" / "keys.env").write_text("x")                                           # ignored: not part of the checkout
    assert _journey(tmp_path / "j2", repo=repo).doc["qualifying"] is True
    (repo / "shadow.py").write_text("x")                                                      # untracked: the checkout is not its commit
    assert journey.repo_identity(repo)["repo_dirty"] is True
    assert _journey(tmp_path / "j3", repo=repo).doc["qualifying"] is False
    (repo / "shadow.py").unlink()
    j = _journey(repo / "out-inside", repo=repo)                                               # the run's own --out inside the checkout
    assert j.doc["qualifying"] is True, j.doc["non_qualifying"]
    harness = _git_repo(tmp_path / "harness", {"b.txt": "b"})
    monkeypatch.setattr(journey, "HARNESS_ROOT", harness)                                     # a harness from another, clean commit that was never published:
    j4u = _journey(tmp_path / "j4u", repo=repo).doc                                            # a clean checkout of a local commit proves nothing
    assert j4u["qualifying"] is False and any("not reachable from origin/main" in w for w in j4u["non_qualifying"])
    import subprocess
    subprocess.run(["git", "-C", str(harness), "tag", "origin/main", "HEAD"], check=True)                 # a TAG named like the branch publishes nothing
    j4t = _journey(tmp_path / "j4t", repo=repo).doc
    assert j4t["qualifying"] is False and any("not reachable from origin/main" in w for w in j4t["non_qualifying"])
    subprocess.run(["git", "-C", str(harness), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    j4 = _journey(tmp_path / "j4", repo=repo).doc                                              # published: a corrected harness requalifies the same installer
    assert j4["qualifying"] is True and j4["harness_commit"] != j4["repo_commit"] and any("harness ran from commit" in n for n in j4["notes"])
    (harness / "b.txt").write_text("changed")                                                 # a changed harness
    assert any("harness's own checkout" in w for w in _journey(tmp_path / "j5", repo=repo).doc["non_qualifying"])


def test_delta_d9_the_lima_overlay_copies_only_tracked_files(tmp_path):
    import subprocess
    repo = _git_repo(tmp_path / "repo", {"packaging/acceptance/integrated_journey/journey.py": "x", "deploy/apps/compose.yml": "x",
                                         ".gitignore": "deploy/apps/.suite/\n", "README": "x"})
    (repo / "deploy" / "apps" / ".suite").mkdir()
    (repo / "deploy" / "apps" / ".suite" / "keys.env").write_text("SECRET=example\n")
    (repo / "deploy" / "apps" / "untracked.txt").write_text("x")
    (repo / "packaging" / "acceptance" / "integrated_journey" / "journey.py").write_text("changed")
    script = IJ / "checkout_state.sh"
    run = lambda *a: subprocess.run(["bash", str(script), *a], capture_output=True, timeout=60)  # noqa: E731
    listed = run("overlay", str(repo))
    assert listed.returncode == 0
    assert sorted(listed.stdout.decode().split("\0")[:-1]) == ["deploy/apps/compose.yml", "packaging/acceptance/integrated_journey/journey.py"]
    assert run("dirty", str(repo)).stdout.strip() == b"1"
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "--", "."], check=True)
    assert run("dirty", str(repo)).stdout.strip() == b"1"                                     # the untracked file still counts
    (repo / "deploy" / "apps" / "untracked.txt").unlink()
    assert run("dirty", str(repo)).stdout.strip() == b"0"                                     # the ignored keys file does not
    (repo / "deploy" / "apps" / "keys.env").write_text("x")
    subprocess.run(["git", "-C", str(repo), "add", "deploy/apps/keys.env"], check=True)
    assert run("overlay", str(repo)).returncode != 0                                          # a tracked keys file is refused outright
    lima = (IJ / "run_linux_lima.sh").read_text()
    assert "checkout_state.sh\" overlay" in lima and "-cf \"$STAGE/overlay.tar\" packaging/acceptance/integrated_journey deploy/apps" not in lima


def test_delta_d10_an_earlier_runs_scratch_containers_are_removed_and_nothing_else(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(platforms, "account_home", lambda: tmp_path)
    root = tmp_path / "Library" / "Containers"
    names = [platforms.STORE_BUNDLE_PREFIX + "0badc0de", platforms.STORE_BUNDLE_PREFIX + "0badc0de.rails-mcp",
             "io.redevops.agentic-apps.r0prime.mas", "io.redevops.agentic-apps", platforms.STORE_BUNDLE_PREFIX + "xyz",
             "io.redevops.sandboxspike.uicheck", platforms.STORE_BUNDLE_PREFIX + "0badc0de0"]
    for n in names:
        (root / n / "Data").mkdir(parents=True)
    assert platforms.sweep_scratch_containers() == {"removed": sorted(names[:2]), "left": []}
    assert sorted(p.name for p in root.iterdir()) == sorted(names[2:])
    monkeypatch.setattr(platforms, "STORE_LOCK_DIR", tmp_path)
    monkeypatch.setattr(platforms, "_STORE_LOCK", [])
    platforms.store_run_lock()
    try:
        other = subprocess.run([sys.executable, "-c", "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import platforms\n"
                                "platforms.STORE_LOCK_DIR = Path(sys.argv[2])\n"
                                "try:\n    platforms.store_run_lock()\nexcept platforms.PlatformError:\n    sys.exit(7)", str(IJ), str(tmp_path)],
                               env={"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path / "elsewhere")}, timeout=60)
        assert other.returncode == 7                                                           # a second Store run waits its turn
    finally:
        for f in platforms._STORE_LOCK:
            f.close()


def test_delta_d11_a_rehearsal_has_its_own_exit_code_and_never_reads_as_pass(tmp_path):
    status = _load("status")
    assert journey.exit_code("REHEARSAL") == 4 and journey.exit_code("PASS") == 0 and journey.exit_code("FAIL") == 1
    assert "3: qualified only with the listed exceptions" in gr.__doc__ and journey.exit_code("REHEARSAL") not in (0, 1, 2, 3)
    j = _journey(tmp_path)
    j.non_qualifying("a development run")
    for st in j.steps.values():
        st["status"] = "pass"
    j.write()
    doc = json.loads((j.out / "journey.json").read_text())
    table = status.table([doc])
    assert doc["verdict"] == "REHEARSAL" and "rehearsal pass" in table and "REHEARSAL, not qualifying" in table
    assert not re.search(r"\| PASS( \||$)", table), table



# ── the second delta review of deed623e (E1-E4) ─────────────────────────────────────────────────────────────────────────────────────

def test_e1_both_journeys_answer_help(capsys):
    for mod in (journey, team_journey):
        with pytest.raises(SystemExit) as e:
            mod.main(["--help"])
        assert e.value.code == 0, mod.__name__
    assert "--projects-image" in capsys.readouterr().out


def _attrs_read(mod, cls_names):
    """Every ``self.a.<name>`` (and ``a.<name>`` on the parsed namespace) the given classes of a module read, from its source."""
    import ast
    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name in cls_names:
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Attribute) and sub.value.attr == "a"
                        and isinstance(sub.value.value, ast.Name) and sub.value.value.id == "self"):
                    out.add(sub.attr)
                elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in ("getattr", "hasattr") and sub.args:
                    first = sub.args[0]
                    if (isinstance(first, ast.Attribute) and first.attr == "a" and len(sub.args) > 1
                            and isinstance(sub.args[1], ast.Constant) and isinstance(sub.args[1].value, str)):
                        out.add(sub.args[1].value)
    return out


def test_e1_every_option_the_journeys_read_is_one_their_command_line_parses(tmp_path):
    """The team journey's --projects-image was lost from its parser while the class still read it: every run failed. The attributes the
    classes read are taken from their source, so a lost or renamed option fails here."""
    for mod, classes, argv in (
            (journey, {"Journey"}, ["--platform", "macos-dmg", "--installer", str(tmp_path / "x.dmg"), "--out", str(tmp_path / "o1")]),
            (team_journey, {"TeamJourney"}, ["--out", str(tmp_path / "o2")])):
        read = _attrs_read(mod, classes)
        assert read, mod.__name__
        parsed = vars(mod.parse_args(argv))
        assert not read - set(parsed), (mod.__name__, sorted(read - set(parsed)))
    assert team_journey.parse_args(["--out", str(tmp_path / "o3"), "--projects-image", "example.invalid/p@sha256:" + "0" * 64]).projects_image


def test_e2_a_checkout_whose_status_cannot_be_read_is_dirty(tmp_path):
    import subprocess
    script = IJ / "checkout_state.sh"
    plain = tmp_path / "not-git"
    plain.mkdir()
    r = subprocess.run(["bash", str(script), "dirty", str(plain)], capture_output=True, timeout=60,
                       env={"PATH": "/usr/bin:/bin", "GIT_CEILING_DIRECTORIES": str(tmp_path)})
    assert r.returncode == 0 and r.stdout.strip() == b"1"
    repo = _git_repo(tmp_path / "repo", {"a.txt": "a"})
    (repo / ".git" / "index").write_bytes(b"not an index")                                    # rev-parse works, status does not
    r = subprocess.run(["bash", str(script), "dirty", str(repo)], capture_output=True, timeout=60)
    assert r.stdout.strip() == b"1"


def test_e3_the_environment_names_the_commit_only_for_the_linux_vms_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("JOURNEY_REPO_COMMIT", "a" * 40)
    monkeypatch.setenv("JOURNEY_REPO_DIRTY", "0")
    monkeypatch.setattr(journey, "HARNESS_ROOT", tmp_path)
    monkeypatch.delenv("JOURNEY_REPO_FROM_ARCHIVE", raising=False)
    assert journey.repo_identity(tmp_path, archive_ok=True)["repo_commit"] == ""               # not marked as the VM's archive
    monkeypatch.setenv("JOURNEY_REPO_FROM_ARCHIVE", "1")
    assert journey.repo_identity(tmp_path)["repo_commit"] == ""                                # not a platform that gets an archive
    for platform_ in ("macos-dmg", "macos-store"):
        j = _journey(tmp_path / platform_, repo=tmp_path, platform=platform_)
        assert j.doc["qualifying"] is False and j.doc["repo_commit"] == "", platform_
    t = _team(tmp_path / "team", repo=tmp_path)
    assert t.doc["qualifying"] is False and t.doc["repo_commit"] == ""
    assert _journey(tmp_path / "deb", repo=tmp_path, platform="linux-deb").doc["repo_commit"] == "a" * 40
    for gid in ("integrated-journey-macos-dmg", "integrated-journey-macos-store", TEAM):
        assert GATES[gid]["require_equals"]["repo_commit_from"] == "git", gid
    assert "JOURNEY_REPO_FROM_ARCHIVE=1" in (IJ / "run_linux_lima.sh").read_text()


def test_e4_the_store_lock_does_not_depend_on_tmpdir(monkeypatch):
    import tempfile
    first = platforms.store_lock_path()
    monkeypatch.setenv("TMPDIR", "/var/empty")
    monkeypatch.setattr(tempfile, "tempdir", "/var/empty")
    assert platforms.store_lock_path() == first and first.parent == Path("/tmp")


@pytest.mark.parametrize("case", ["real", "wrong_project", "other_tenant", "no_frontend", "shared_port", "other_address"])
def test_team_bank_seed_requires_this_synthetic_erp(monkeypatch, case):
    tenant = {"synthetic": case != "real", "slug": "different" if case == "other_tenant" else "summit-roofing",
              "currency": "USD"}
    suite = argparse.Namespace(project="another" if case == "wrong_project" else "isuite-ft-fixture", env={})
    client = argparse.Namespace(base="http://127.0.0.1:42003")

    def inspect(cmd, **kwargs):
        if cmd[1] == "ps":
            assert "label=com.docker.compose.project=isuite-ft-fixture" in cmd
            assert "label=com.docker.compose.service=erpnext-frontend" in cmd
            return "" if case == "no_frontend" else "fixture"
        assert cmd == ["docker", "port", "fixture", "8080/tcp"]
        return "0.0.0.0:42003" if case == "shared_port" else "127.0.0.1:42004"

    monkeypatch.setattr(team_journey.subprocess, "check_output", inspect)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: pytest.fail("unbound write attempted"))
    with pytest.raises(team_journey.StepFailed):
        team_journey.seed_team_bank(suite, client, tenant, "2026-12-16")


def test_team_bank_refuses_redirect_before_any_write(monkeypatch):
    import http.server
    import threading

    seen = []

    class Fixture(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path.startswith("/api/resource/Account?"):
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
            else:
                self.send_response(403)
            self.end_headers()

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Fixture) as server:
        host = f"127.0.0.1:{server.server_port}"
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            monkeypatch.setattr(team_journey.subprocess, "check_output",
                                lambda cmd, **kw: "fixture" if cmd[1] == "ps" else host)
            monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
            monkeypatch.setenv("no_proxy", "")
            client = argparse.Namespace(base="http://" + host, headers=lambda: {"authorization": "fixture"})
            suite = argparse.Namespace(project="isuite-ft-fixture", env={})
            tenant = {"synthetic": True, "slug": "summit-roofing", "currency": "USD", "name": "Summit"}
            with pytest.raises(team_journey.StepFailed, match="HTTP 302"):
                team_journey.seed_team_bank(suite, client, tenant, "2026-12-16")
            assert len(seen) == 1 and seen[0].startswith("/api/resource/Account?")
            erp = cores.ERPNext({"base_url": client.base})
            with pytest.raises(cores.CoreError, match="HTTP 302"):
                erp.ok("/api/resource/Account", {"fields": "name"})
            assert len(seen) == 2 and seen[1].startswith("/api/resource/Account?")
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_team_amendment_requires_exact_erp_observation(tmp_path):
    t = _team(tmp_path)
    original = "ACC-PAY-TEST"
    t.ctx["manifest"] = {"seed": {"erpnext": {"correction_payment_entry": original}}}
    row = dict(name="amended", amended_from=original, reference_no="SUITE-PAY-3001", docstatus=1,
               paid_amount=2400, received_amount=2400, paid_from_account_currency="USD", paid_to_account_currency="USD")
    observed = [row]
    t.ctx["cores"] = {"erpnext": argparse.Namespace(ok=lambda path, args: {"data": observed})}
    assert t._confirmed_amendment() == "amended"
    for observed in ([], [row, row], [dict(row, docstatus=0)], [dict(row, amended_from="other")],
                     [dict(row, reference_no="other")], [dict(row, paid_amount=2040)],
                     [dict(row, received_amount=2040)], [dict(row, paid_to_account_currency="EUR")]):
        with pytest.raises(team_journey.StepFailed):
            t._confirmed_amendment()


def test_launch_and_repeat_use_kernel_candidate_ids(tmp_path):
    j = _journey(tmp_path)
    j.ctx["manifest"] = {"seed": {"twenty": {"lead_person_id": "p-1", "lead_email": "a@example.invalid"},
                                   "erpnext": {"overdue_invoice": "INV-1"}, "chatwoot": {"urgent_conversation_id": 17}}}
    assert [j._subject_id(t) for t in journey.TEMPLATES if t.get("scope") != "team"] == ["p-1", "erpnext:INV-1", "17"]


def test_repeat_cannot_pass_on_incomplete_candidates_or_a_launchable_preview(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    for i, (preview, listed) in enumerate([(None, {}), (True, {"candidates": []}), (None, {"candidates": [{}]}), (None, {"candidates": []})]):
        api = {"/preview": {"status": 200, "json": {"can_launch": preview}}, "/candidates": {"status": 200, "json": listed}}
        ui = _UI(launch_error=journey.UiError("does not offer the seeded record"), api=api)
        j = _lead_journey(tmp_path / str(i), ui, 3)
        assert not j.run_step("lead-to-followup-repeat", lambda: j.s_tpl_repeat(LEAD))


def test_repeat_needs_positive_evidence_of_refusal_for_the_same_subject(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    j = _lead_journey(tmp_path, _UI(), 3)
    monkeypatch.setattr(j, "_launch_and_wait", lambda tpl: {"approval": None})
    assert not j.run_step("lead-to-followup-repeat", lambda: j.s_tpl_repeat(LEAD))
    plan = {"template": "lead_followup", "subject": {"id": "p-1"}, "can_launch": False, "blocked": ["held"]}
    for i, (status, change) in enumerate([(404, {}), (200, {"template": "other"}), (200, {"subject": {"id": "p-2"}}),
                                          (200, {"blocked": []})]):
        api = {"/preview": {"status": status, "json": {**plan, **change}}, "/candidates": {"status": 200, "json": {"candidates": []}}}
        ui = _UI(launch_error=journey.UiError("does not offer the seeded record"), api=api)
        j = _lead_journey(tmp_path / str(i), ui, 3)
        assert not j.run_step("lead-to-followup-repeat", lambda: j.s_tpl_repeat(LEAD))


@pytest.mark.parametrize("change,accepted", [({}, True), ({"status": 404}, False), ({"asked_model": "other"}, False),
                                               ({"text_chars": 0}, False), ({"completion_tokens": 0}, False)])
def test_saved_key_requires_a_successful_answer_from_the_probe(tmp_path, change, accepted):
    j = _journey(tmp_path)
    call = dict(method="POST", status=200, asked_model=j.MODEL_KEY_ALIAS, auth_sha256_12="match",
                completion=True, text_chars=2, completion_tokens=1)
    call.update(change)
    for ok in (True, False):
        calls = iter([[], [call, {"method": "POST"}]])
        j.ctx.update(keyed_endpoint="e", model_key_hash="match", model=argparse.Namespace(calls_now=lambda: next(calls)),
                     ui=_UI(api={"/test": {"status": 200, "json": {"test": {"ok": ok}}}}))
        result = j._model_key_used()
        assert result["key_sent"] and result["right_key"] is (accepted and ok)


@pytest.mark.parametrize("origin", ["http://127.0.0.1:8@example.invalid", "http://127.0.0.1:8000/path", "http://127.0.0.1:65536"])
def test_model_relay_requires_a_loopback_origin(tmp_path, origin):
    with pytest.raises(ValueError):
        model_server.RecordingFront(origin, "test", "real", tmp_path / "calls")


@pytest.mark.parametrize("case,expected", [
    ("ok", {"matched": 1}), ("missing", {"missing": 1}),
    ("duplicate", {"duplicate": 1, "additional_bills": 1}),
    ("wrong_customer", {"identity_review": 1}), ("wrong_ref", {"identity_review": 1}),
    ("wrong_company", {"identity_review": 1}), ("currency", {"amount_review": 1}),
    ("amount", {"amount_review": 1}), ("draft", {"status_review": 1}),
    ("paid", {"collection_review": 1}), ("partial", None),
    ("unexpected", {"additional_bills": 1, "matched": 1}),
    ("erp_duplicate", {"identity_review": 1}), ("bool_status", {"identity_review": 1}),
])
def test_lago_vs_erp_billing(case, expected):
    billing = _load("billing_review")
    sample = {"accounts": [{"name": "Sample", "key": "a", "invoices": [
        {"ref": "R", "lago": True, "lines": [{"qty": 2, "rate": 10}]}]}]}
    tenants = {"erpnext": {"sales_invoice_ids": {"R": "S"}, "company": "Co", "customers": {"a": "C"}},
               "lago": {"customer_external_ids": {"a": "suite-a"}, "invoice_ids": {"R": "I"}}}
    if case == "unexpected":
        sample["accounts"].append({"key": "b", "name": "Other"})
        tenants["lago"]["customer_external_ids"]["b"] = "suite-b"
    row = {"lago_id": "I", "metadata": [{"key": "suite_ref", "value": "R"}]}

    class Site:
        def ok(self, path, params=None):
            if path == "/api/v1/invoices":
                if params["external_customer_id"] == "suite-b":
                    return {"invoices": [dict(row, lago_id="Z")], "meta": {"total_count": 1}}
                assert params["external_customer_id"] == "suite-a"
                rows = [] if case == "missing" else [row]
                if case == "duplicate":
                    rows.append(dict(row, lago_id="J"))
                return {"invoices": rows, "meta": {"total_count": len(rows) + int(case == "partial")}}
            if path == "/api/v1/invoices/I":
                return {"invoice": {**row, "customer": {"external_id": "B" if case == "wrong_customer" else "suite-a"},
                                    "metadata": [] if case == "wrong_ref" else row["metadata"],
                                    "status": "draft" if case == "draft" else "finalized",
                                    "currency": "EUR" if case == "currency" else "USD",
                                    "total_amount_cents": 2001 if case == "amount" else 2000,
                                    "payment_status": "succeeded" if case == "paid" else "pending"}}
            if path == "/api/resource/Sales%20Invoice":
                return {"data": [{"name": "S"}] * (2 if case == "erp_duplicate" else 1)}
            assert path == "/api/resource/Sales%20Invoice/S"
            return {"data": {"name": "S", "company": "B" if case == "wrong_company" else "Co",
                             "customer": "C", "docstatus": True if case == "bool_status" else 1, "remarks": "R Sample", "currency": "USD",
                             "grand_total": 20, "outstanding_amount": 0 if case == "paid" else 20}}

    clients = {"erpnext": Site(), "lago": Site()}
    if expected is None:
        with pytest.raises(ValueError, match="incomplete"):
            billing.review_billing(clients, tenants, sample)
    else:
        assert billing.review_billing(clients, tenants, sample) == expected


def test_billing_requires_local_synthetic_suite():
    billing = _load("billing_review")
    app = {"base_url": "http://127.0.0.1:8000"}
    manifest = {"tenant": {"currency": "USD", "synthetic": False}, "apps": {"lago": app}}
    with pytest.raises(ValueError):
        billing.check_origins(manifest)
    manifest["tenant"]["synthetic"] = True
    billing.check_origins(manifest)
    app["base_url"] += "@elsewhere.example"
    with pytest.raises(ValueError):
        billing.check_origins(manifest)


def test_a_strict_snap_gets_its_scratch_home_where_the_confined_app_and_an_outside_client_both_see_it(tmp_path, monkeypatch):
    # A strict snap has a private /tmp and may write only its own folders: a scratch home under /tmp was invisible to the MCP helper
    # outside the snap (the agent's token file was written into the snap's private /tmp), so the snap's scratch home is made in
    # ~/snap/<name>/common, which the confined app writes and any client outside the snap reads; other platforms keep the private folder.
    monkeypatch.setattr(journey.Path, "home", classmethod(lambda cls: tmp_path / "user"))
    j = _journey(tmp_path)
    j._private = tmp_path / "private"
    snap = platforms.Installed("linux-snap", tmp_path / "x.snap", "0" * 64, [], None, facts={"snap": "railsapps"})
    home = j._app_home(snap)
    assert home.parent == tmp_path / "user" / "snap" / "railsapps" / "common" and home.name.startswith("isuite-home-") and home.is_dir()
    assert j._app_home(snap) == home                                   # one scratch home for every start of the run (restart keeps state)
    deb = platforms.Installed("linux-deb", tmp_path / "x.deb", "0" * 64, [], None)
    assert j._app_home(deb) == tmp_path / "private" / "home"
