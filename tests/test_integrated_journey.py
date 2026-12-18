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


DESKTOP = {"integrated-journey-macos-dmg", "integrated-journey-macos-store", "integrated-journey-linux-deb"}
TEAM = "integrated-journey-team-template4"


def test_the_three_required_platforms_are_registered_with_every_step_of_the_harness():
    assert set(GATES) == DESKTOP | {TEAM}
    ids = [r["id"] for r in journey.step_table()]
    assert len(ids) == len(set(ids))
    for g in (GATES[i] for i in DESKTOP):
        assert g["required"] == ids and g["min_pass"] == len(ids)
        assert g["list"] == "steps" and g["id_key"] == "id" and g["status"] == "status" and g["file"] == "journey.json"
        assert g["require_equals"]["verdict"] == "PASS" and g["require_equals"]["model_server.is_language_model"] is True
        assert g["require_equals"]["schema"] == journey.SCHEMA
        assert g["scope"] == "qualification" and g["class"] == "real-service"
    assert GATES["integrated-journey-macos-dmg"]["binds"] == GATES["integrated-journey-linux-deb"]["binds"] == "unsigned-installer"
    assert "binds" not in GATES["integrated-journey-macos-store"]       # the Store build is not one of the desktop installers


def test_the_month_end_correction_is_a_team_template_one_desktop_step_and_its_own_required_gate():
    """Owner decision 2026-12-18: template 4 needs a second approver, so it is offered on team deployments only. On a desktop the gate
    checks that it is shown that way and cannot be run; it is run, approved by a second person and read back on a team deployment."""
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
    assert g["require_equals"] == {"schema": journey.SCHEMA, "platform": team_journey.PLATFORM, "verdict": "PASS"}
    assert g["scope"] == "qualification" and g["class"] == "real-service" and g["file"] == "journey.json" and "binds" not in g
    assert team_journey.TEMPLATE["id"] == "month-end-payment-correction"


def test_the_team_gate_compares_people_one_person_holds_two_credentials_and_the_unmapped_one_names_nobody(tmp_path):
    """Review B2 on #1188: separation of duties compares people (AGENTIC_OS_PEOPLE), never credential names."""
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
                           model_server="builtin", model_path="", model_alias="m", suite_cmd="", suite_manifest="", suite_timeout=10, keep_suite=False)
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
    assert doc["verdict"] == "FAIL" and doc["summary"]["first_failures_by_workstream"] == {"F": ["install"]}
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
    assert platforms.STORE_BUNDLE_ID.startswith(platforms.SCRATCH_PREFIX) and platforms.STORE_BUNDLE_ID.count(".") == 3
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
