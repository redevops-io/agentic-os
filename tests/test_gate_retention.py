"""The retention check (packaging/acceptance/gate_retention.py): a candidate cannot be reported qualified when a required gate is missing,
skipped or unsupported without being listed. Every way of losing a gate is a test here, on evidence built from the list itself. The list is
also held against the candidate workflow, and against a floor of gate ids so that removing one is a visible change of two files."""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ACC = REPO / "packaging" / "acceptance"
spec = importlib.util.spec_from_file_location("gate_retention", ACC / "gate_retention.py")
gr = importlib.util.module_from_spec(spec)
sys.modules["gate_retention"] = gr
spec.loader.exec_module(gr)

MANIFEST = json.loads((ACC / "required_gates.json").read_text(encoding="utf-8"))
WORKFLOW = (REPO / ".github" / "workflows" / "desktop-candidate-acceptance.yml").read_text(encoding="utf-8")

#: the gates established so far. A gate leaves this list only with a stated decision, in the same change that removes it.
FLOOR_CANDIDATE = {"native-check", "dashboards", "data-seed", "data-kept", "state-kept", "retained", "user-context", "functional-gate", "hostile-extraction",
                   "demo-isolation-http", "demo-isolation-ui", "ui-workflow", "context-ui", "pending-ui", "open-screens", "open-screens-webkit", "model-pending",
                   "launcher-window-windows", "launcher-window-linux", "launcher-window-appimage",
                   "failure-states", "damaged-approval-store", "sentinel-environment", "ui-identity"}
FLOOR_MANUAL = {"realmodel-public", "realmodel-pack", "realmodel-pack2", "realmodel-pack3", "model-pending-real", "mcp-installed", "native-approval-rehearsal",
                "native-approval-person", "macos-launcher-window-person", "gate-s-automatic", "gate-s-s6-person", "published-artifacts-acceptance", "privacy-scan"}


def concrete(gate, cid):
    return cid[:-1] + " x" if cid.endswith("*") else cid


def passing_doc(gate, variant):
    """The smallest result document that satisfies a gate."""
    kind = gate.get("kind", "checks")
    if kind in ("demo-http", "demo-ui"):
        doc = {"problems": [], "states": {n: {**m, "problems": [], "skipped": None} for n, m in gate["states"].items()}}
        for dotted, value in gate.get("require_numbers", {}).items():
            node, leaf = dotted.split(".")
            doc.setdefault(node, {})[leaf] = value
        return doc
    if kind == "state-after":
        return {"lost": [], "served": True, "ready": True}
    if kind == "person":
        return {"result": "pass", "by": "a person", "date": "2026-01-01", "evidence": ["shot.png"]}
    if kind == "privacy":
        return {"schema": "redevops.privacy-scan/1", "files": 18, "members": 100, "findings": [], "installers_not_opened": []}
    ids = []
    for want in gate.get("required", []):
        if isinstance(want, dict):
            if not variant.startswith(tuple(want["variants"])):
                continue
            want = want["check"]
        ids.append(concrete(gate, want))
    ids += [f"filler check number {'x' * (i + 1)}" for i in range(max(0, gate.get("min_pass", 1) - len(ids)))]
    rows = []
    for cid in ids:
        row = {gate.get("id_key", "id"): cid}
        if "ok" in gate:
            row[gate["ok"]] = True
        else:
            row[gate.get("status", "status")] = "PASS"
        rows.append(row)
    doc = {gate["list"]: rows} if gate.get("list") else rows
    if isinstance(doc, dict):
        for dotted, minimum in gate.get("require_numbers", {}).items():
            node = doc
            *path, leaf = dotted.split(".")
            for part in path:
                node = node.setdefault(part, {})
            node[leaf] = minimum
        for key in gate.get("require_keys", []):
            doc[key] = ["recorded"]
        if gate["id"] == "ui-identity":
            doc.setdefault("ui", {})["fingerprint"] = "f" * 64
        for dotted, value in gate.get("require_equals", {}).items():
            node = doc
            *path, leaf = dotted.split(".")
            for part in path:
                node = node.setdefault(part, {})
            node[leaf] = value
    return doc


def write(path: Path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def slug(text):
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")


def make_evidence(root: Path):
    ev, manual = root / "evidence", root / "manual"
    for v in MANIFEST["variants"]:
        d = ev / slug(v)
        steps = {s["id"]: {"outcome": "success"} for s in MANIFEST["candidate_steps"] if gr.applies(s, v, MANIFEST)}
        write(d / "variant.json", {"job": "candidate", "variant": v, "candidate_run_id": "1", "steps": steps})
        for g in MANIFEST["candidate_gates"]:
            if gr.applies(g, v, MANIFEST):
                write(d / g["file"], passing_doc(g, v))
        for source in MANIFEST["upgrade_from"]:
            u = ev / slug(f"upgrade {v} {source}")
            write(u / "variant.json", {"job": "upgrade", "variant": v, "from": source})
            for g in MANIFEST["upgrade_gates"]:
                write(u / g["file"], passing_doc(g, v))
    for g in MANIFEST["manual_gates"]:
        write(manual / g["dir"] / g["file"], passing_doc(g, g["variant"]))
        write(manual / g["dir"] / "tested.json", {"artifact": "installer", "sha256": "0" * 64})
    return ev, manual


@pytest.fixture()
def tree(tmp_path):
    return make_evidence(tmp_path)


def run(ev, manual=None, scope="ci", exceptions=()):
    return gr.evaluate(MANIFEST, scope, ev, manual, list(exceptions))


def gate(gid, key="candidate_gates"):
    return next(g for g in MANIFEST[key] if g["id"] == gid)


def blocking(report):
    return {(f["gate"], f["variant"], f["status"]) for f in report["blocking"]}


MAC, DEB = "macos-arm64 (dmg)", "linux-amd64 (deb)"


def test_complete_evidence_is_qualified_in_every_scope(tree):
    ev, manual = tree
    for scope in gr.SCOPES:
        report = run(ev, manual, scope)
        assert report["verdict"] == "QUALIFIED", (scope, report["blocking"][:10])


def edit_json(path, change):
    doc = json.loads(path.read_text())
    change(doc)
    write(path, doc)


def test_a_missing_result_file(tree):
    ev, _ = tree
    (ev / slug(MAC) / gate("hostile-extraction")["file"]).unlink()
    r = run(ev)
    assert r["verdict"] == "NOT QUALIFIED" and ("hostile-extraction", MAC, "missing") in blocking(r)


def test_a_missing_variant(tree):
    ev, _ = tree
    (ev / slug(DEB) / "variant.json").unlink()
    r = run(ev)
    assert r["verdict"] == "NOT QUALIFIED" and ("native-check", DEB, "missing") in blocking(r)


def test_a_skipped_check_even_when_the_script_marked_it_ok(tree):
    ev, _ = tree
    edit_json(ev / slug(MAC) / gate("hostile-extraction")["file"], lambda d: d["checks"].append({"id": "XP-9 later", "ok": True, "skipped": True}))
    assert ("hostile-extraction", MAC, "skipped") in blocking(run(ev))


def test_unsupported_counts_only_when_listed(tree):
    ev, _ = tree
    g = gate("ui-workflow")
    edit_json(ev / slug(MAC) / g["file"], lambda d: d["results"].append({"name": "a new thing", "status": "UNSUPPORTED"}))
    assert ("ui-workflow", MAC, "unsupported") in blocking(run(ev))
    listed = g["allowed_unsupported"][0]["check"]
    edit_json(ev / slug(MAC) / g["file"], lambda d: d["results"].__setitem__(-1, {"name": listed, "status": "UNSUPPORTED"}))
    r = run(ev)
    assert not [f for f in r["blocking"] if f["status"] == "unsupported"] and r["standing_unsupported"]


def test_a_result_with_no_check_is_not_a_pass(tree):
    ev, _ = tree
    write(ev / slug(MAC) / gate("context-ui")["file"], {"results": [], "pass": 0, "fail": 0})
    assert ("context-ui", MAC, "fail") in blocking(run(ev))


def test_a_required_check_that_disappeared_is_missed_even_when_the_count_is_made_up(tree):
    ev, _ = tree
    g = gate("user-context")
    want = next(c for c in g["required"] if isinstance(c, str) and not c.endswith("*"))

    def swap(d):
        d["checks"] = [r for r in d["checks"] if r["id"] != want] + [{"id": "an easier check", "ok": True}]
    edit_json(ev / slug(MAC) / g["file"], swap)
    r = run(ev)
    assert any(f["check"] == want and f["status"] == "missing" for f in r["blocking"])


def test_a_failure_count_without_a_failing_row_is_a_failure(tree):
    ev, _ = tree
    edit_json(ev / slug(MAC) / gate("retained")["file"], lambda d: d.update(summary={"fail": 1}))
    assert ("retained", MAC, "fail") in blocking(run(ev))


@pytest.mark.parametrize("outcome,status", [("skipped", "skipped"), ("failure", "fail"), (None, "missing")])
def test_a_workflow_step_that_did_not_run(tree, outcome, status):
    ev, _ = tree
    sid = next(s["id"] for s in MANIFEST["candidate_steps"] if gr.applies(s, MAC, MANIFEST))
    edit_json(ev / slug(MAC) / "variant.json", lambda d: d["steps"].__setitem__(sid, {"outcome": outcome} if outcome else {}))
    assert ("step " + sid, MAC, status) in blocking(run(ev))


def test_a_browser_sweep_that_skipped_every_state_is_not_a_pass(tree):
    """demo_isolation.py --ui exits 0 and reports no problem when no browser can be launched."""
    ev, _ = tree
    g = gate("demo-isolation-ui")
    write(ev / slug(MAC) / g["file"], {"problems": [], "states": {n: {"screens": None, "skipped": "no Chromium for Playwright", "problems": []} for n in g["states"]}})
    r = run(ev)
    assert {("demo-isolation-ui", MAC, "skipped")} <= blocking(r)


def test_an_open_screen_run_against_another_ui_than_the_bundled_one_does_not_count(tree):
    ev, _ = tree
    g = gate("open-screens")
    edit_json(ev / slug(MAC) / g["file"], lambda d: d.update(ui={"override": True}))
    assert ("open-screens", MAC, "fail") in blocking(run(ev))


def test_variants_that_served_different_ui_bytes_are_not_one_candidate(tree):
    ev, _ = tree
    edit_json(ev / slug(DEB) / gate("ui-identity")["file"], lambda d: d["ui"].update(fingerprint="e" * 64))
    assert ("one UI", "-", "fail") in blocking(run(ev))


def test_an_overridden_ui_does_not_count(tree):
    ev, _ = tree
    edit_json(ev / slug(MAC) / gate("ui-identity")["file"], lambda d: d["ui"].update(override=True))
    assert ("ui-identity", MAC, "fail") in blocking(run(ev))


def test_demo_isolation_with_fewer_sentinels_than_the_shipped_dependencies_give_is_not_a_pass(tree):
    """On a bare Python the sweep silently watched 388 sentinels instead of 421."""
    ev, _ = tree
    edit_json(ev / slug(MAC) / gate("demo-isolation-http")["file"], lambda d: d["sentinels"].update(total=388, whole=250, entities=59, providers=30))
    assert ("demo-isolation-http", MAC, "fail") in blocking(run(ev))


@pytest.mark.parametrize("state", ["inspection-unreachable", "inspected"])
def test_the_inspection_states_are_required_of_both_isolation_sweeps(tree, state):
    ev, _ = tree
    for gid in ("demo-isolation-http", "demo-isolation-ui"):
        edit_json(ev / slug(MAC) / gate(gid)["file"], lambda d: d["states"].pop(state))
    assert {("demo-isolation-http", MAC, "missing"), ("demo-isolation-ui", MAC, "missing")} <= blocking(run(ev))


def test_only_the_listed_open_screen_row_may_be_unsupported(tree):
    ev, _ = tree
    g = gate("open-screens")
    listed = g["allowed_unsupported"][0]["check"]
    assert listed == "E3 an agent withdraws its proposal"
    edit_json(ev / slug(MAC) / g["file"], lambda d: next(r for r in d["results"] if r["name"] == listed).update(status="UNSUPPORTED"))
    assert not [f for f in run(ev)["blocking"] if f["gate"] == "open-screens"]
    edit_json(ev / slug(MAC) / g["file"], lambda d: next(r for r in d["results"] if r["name"] != listed).update(status="UNSUPPORTED"))
    assert ("open-screens", MAC, "unsupported") in blocking(run(ev))


def test_no_workflow_step_may_serve_another_ui():
    assert not [line for line in WORKFLOW.splitlines() if ("PROJECTS_UI_DIR" in line or "AA_UI_DIR" in line) and not line.lstrip().startswith("#")]


def test_a_missing_upgrade_run(tree):
    ev, _ = tree
    source = MANIFEST["upgrade_from"][-1]
    (ev / slug(f"upgrade {DEB} {source}") / "variant.json").unlink()
    assert (f"upgrade-with-approvals from {source}", DEB, "missing") in blocking(run(ev))


def test_variants_of_two_different_builds_are_not_one_candidate(tree):
    ev, _ = tree
    edit_json(ev / slug(DEB) / "variant.json", lambda d: d.update(candidate_run_id="2"))
    assert ("one candidate", "-", "fail") in blocking(run(ev))


def test_two_evidence_directories_for_one_variant(tree, tmp_path):
    ev, _ = tree
    write(ev / "again" / "variant.json", {"job": "candidate", "variant": MAC, "candidate_run_id": "1", "steps": {}})
    assert ("evidence", "-", "fail") in blocking(run(ev))


def exc(gid, variant, status, check="", **kw):
    return {"gate": gid, "variant": variant, "status": status, "check": check, "reason": "stated", "approved_by": "owner", **kw}


def test_a_listed_exception_is_reported_as_such_and_never_as_an_unqualified_pass(tree, tmp_path):
    ev, _ = tree
    (ev / slug(MAC) / gate("pending-ui")["file"]).unlink()
    r = run(ev, exceptions=[exc("pending-ui", MAC, "missing")])
    assert r["verdict"] == "QUALIFIED WITH LISTED EXCEPTIONS" and r["excepted"][0]["approved_by"] == "owner"
    assert "EXCEPTED" in gr.render(r)
    elsewhere = run(ev, exceptions=[exc("pending-ui", DEB, "missing")])
    assert elsewhere["verdict"] == "NOT QUALIFIED" and elsewhere["unused_exceptions"]


@pytest.mark.parametrize("bad", [exc("retained", MAC, "fail"), exc("*", MAC, "missing"), exc("retained", "*", "missing"),
                                 {"gate": "retained", "variant": MAC, "status": "missing", "reason": "x"}])
def test_a_failure_cannot_be_excepted_and_an_exception_must_be_complete_and_exact(tmp_path, bad):
    path = tmp_path / "e.json"
    write(path, [bad])
    with pytest.raises(gr.Misconfigured):
        gr.load_exceptions(str(path))


def test_the_command_line_exit_status(tree, tmp_path, capsys):
    ev, _ = tree
    assert gr.main(["--scope", "ci", "--evidence", str(ev), "--out", str(tmp_path / "r.json")]) == 0
    (ev / slug(MAC) / gate("pending-ui")["file"]).unlink()
    assert gr.main(["--scope", "ci", "--evidence", str(ev)]) == 1
    write(tmp_path / "e.json", [exc("pending-ui", MAC, "missing")])
    assert gr.main(["--scope", "ci", "--evidence", str(ev), "--exceptions", str(tmp_path / "e.json")]) == 3
    write(tmp_path / "e.json", [exc("retained", MAC, "fail")])
    assert gr.main(["--scope", "ci", "--evidence", str(ev), "--exceptions", str(tmp_path / "e.json")]) == 2
    assert gr.main(["--scope", "ci", "--evidence", str(tmp_path / "empty")]) == 1


def test_qualification_needs_the_hand_run_gates_and_a_person_where_only_a_person_can(tree):
    ev, manual = tree
    r = run(ev, None, "qualification")
    assert r["verdict"] == "NOT QUALIFIED" and {f["gate"] for f in r["blocking"]} >= {"realmodel-pack3", "mcp-installed", "macos-launcher-window-person"}
    person = gate("macos-launcher-window-person", "manual_gates")
    edit_json(manual / person["dir"] / person["file"], lambda d: d.pop("by"))
    assert ("macos-launcher-window-person", person["variant"], "fail") in blocking(run(ev, manual, "qualification"))
    (manual / gate("mcp-installed", "manual_gates")["dir"] / "tested.json").unlink()
    assert any(f["gate"] == "mcp-installed" and f["check"] == "tested.json" for f in run(ev, manual, "qualification")["blocking"])
    assert "published-artifacts-acceptance" in run(ev, manual, "qualification")["not_in_this_scope"]


@pytest.mark.parametrize("doc", [{"files": 0, "findings": [], "installers_not_opened": []}, {"files": 3, "findings": [{"rule": "r"}], "installers_not_opened": []},
                                 {"files": 3, "findings": [], "installers_not_opened": ["x.msi"]}])
def test_the_privacy_scan_gate_needs_a_scan_that_opened_everything_and_found_nothing(tree, doc):
    ev, manual = tree
    g = gate("privacy-scan", "manual_gates")
    write(manual / g["dir"] / g["file"], doc)
    assert ("privacy-scan", g["variant"], "fail") in blocking(run(ev, manual, "release"))


def test_a_real_model_run_in_which_the_model_did_not_answer_is_not_a_pass(tree):
    ev, manual = tree
    g = gate("realmodel-public", "manual_gates")
    edit_json(manual / g["dir"] / g["file"], lambda d: d["summary"].update(completion_tokens=0))
    assert ("realmodel-public", g["variant"], "fail") in blocking(run(ev, manual, "qualification"))


# ── the list itself ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_no_established_gate_has_left_the_list():
    assert FLOOR_CANDIDATE <= {g["id"] for g in MANIFEST["candidate_gates"]}
    assert FLOOR_MANUAL <= {g["id"] for g in MANIFEST["manual_gates"]}
    assert len(MANIFEST["variants"]) == 7 and MANIFEST["upgrade_from"] == ["r0prime-v0.1.8", "r0prime-v0.1.10"]
    for g in MANIFEST["candidate_gates"] + MANIFEST["manual_gates"] + MANIFEST["upgrade_gates"]:
        assert g.get("kind") in ("demo-http", "demo-ui", "state-after", "person", "privacy") or g.get("min_pass", 0) >= 1, g["id"]
        for a in g.get("allowed_unsupported", []):
            assert a["reason"].strip(), g["id"]


def test_the_variants_are_the_workflows_variants():
    names = re.findall(r"- \{name: ([^,]+\([^)]*\)), runner:", WORKFLOW)
    assert set(names) == set(MANIFEST["variants"]) and len(set(names)) == 7


def test_every_listed_step_exists_in_the_workflow_and_every_result_file_is_uploaded():
    for s in MANIFEST["candidate_steps"]:
        assert re.search(rf"^\s+id: {re.escape(s['id'])}$", WORKFLOW, re.M), f"no step with id {s['id']}"
    for g in MANIFEST["candidate_gates"] + MANIFEST["upgrade_gates"]:
        if g.get("arrives_with"):
            continue
        assert g["file"] in WORKFLOW, f"{g['id']}: the workflow does not upload {g['file']}"


def test_every_acceptance_script_the_workflow_runs_has_a_gate_or_a_step():
    ran = set(re.findall(r"(?:python3?|node|\"\$SENT_PY\")(?: -I| -B)* packaging/acceptance/([a-z0-9_]+\.(?:py|mjs))", WORKFLOW))
    listed = {g.get("script", "") for g in MANIFEST["candidate_gates"] + MANIFEST["upgrade_gates"]} | set(MANIFEST["other_scripts"])
    assert ran and ran <= listed, ran - listed


def test_the_workflow_runs_the_retention_check_over_every_job():
    job = WORKFLOW[WORKFLOW.index("\n  retention:"):]
    assert "needs: [candidate, upgrade]" in job and "if: always()" in job and "gate_retention.py --scope ci" in job
    assert "toJSON(steps)" in WORKFLOW
