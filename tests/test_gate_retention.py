"""The retention check (packaging/acceptance/gate_retention.py): a candidate cannot be reported qualified when a required gate is missing,
skipped or unsupported without being listed. Every way of losing a gate is a test here, on evidence built from the list itself. The list is
also held against the candidate workflow, and against a floor of gate ids so that removing one is a visible change of two files."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import re
import shutil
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
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsis_manual_fixture as nsf  # noqa: E402

NSIS_KEYS = nsf.make_keys()
for _g in MANIFEST["manual_gates"]:
    if _g.get("kind") == "nsis-manual":
        _g["allowed_signers"] = str(NSIS_KEYS["allowed"])           # the tests' own verifier key: the repository's list is empty on purpose
        _g["register"] = str(NSIS_KEYS["register"])                 # ... and the tests' own owner key and register of verifiers
        _g["release_pubkey"] = str(NSIS_KEYS["release_pub"])
        _g["release_fingerprint"] = NSIS_KEYS["release_fp"]
for _g in MANIFEST["manual_gates"]:
    if _g.get("require_replay"):
        _g["release_pubkey"] = str(NSIS_KEYS["release_pub"])      # a person's review of a flagged reply is attested by the owner's signature (namespace redevops-realmodel-review@v1)
        _g["release_fingerprint"] = NSIS_KEYS["release_fp"]
WORKFLOW = (REPO / ".github" / "workflows" / "desktop-candidate-acceptance.yml").read_text(encoding="utf-8")

#: the gates established so far. A gate leaves this list only with a stated decision, in the same change that removes it.
FLOOR_CANDIDATE = {"native-check", "dashboards", "data-seed", "data-kept", "state-kept", "retained", "user-context", "functional-gate", "hostile-extraction",
                   "demo-isolation-http", "demo-isolation-ui", "ui-workflow", "context-ui", "pending-ui", "open-screens", "open-screens-webkit", "model-pending",
                   "launcher-window-windows", "launcher-window-linux", "launcher-window-appimage",
                   "failure-states", "approval-records", "approval-records-webkit", "capture-ui", "damaged-approval-store", "sentinel-environment", "ui-identity"}
FLOOR_MANUAL = {"independent-blackbox", "realmodel-public", "realmodel-pack", "realmodel-pack2", "realmodel-pack3", "model-pending-real", "mcp-installed", "native-approval-rehearsal",
                "native-approval-person", "macos-launcher-window-person", "gate-s-automatic", "gate-s-s6-person", "published-artifacts-acceptance", "privacy-scan",
                "appimage-window-close-person-amd64", "appimage-window-close-person-arm64",
                "windows-signed-qualification", "windows-signing-link", "windows-signed-uninstaller", "windows-signed-acceptance", "windows-nsis-script-person",
                "integrated-journey-macos-dmg", "integrated-journey-macos-store", "integrated-journey-linux-deb", "integrated-journey-linux-snap",
                "integrated-journey-team-template4"}


ARTIFACTS = {v: hashlib.sha256(("unsigned " + v).encode()).hexdigest() for v in MANIFEST["variants"]}       # the frozen unsigned candidate's installers
SIGNED = {v: hashlib.sha256(("signed " + v).encode()).hexdigest() for v in MANIFEST["variants"]}
#: the candidate installers a hand-run gate binds that are not candidate variants (the integrated journey's snap)
JOURNEY_ARTIFACTS = {g["variant"]: hashlib.sha256(("journey " + g["variant"]).encode()).hexdigest()
                     for g in MANIFEST["manual_gates"] if g.get("binds") == "journey-installer"}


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
        return {"lost": [], "served": True, "ready": True, "files": ["f"] * gate.get("min_files", 1)}
    if kind == "document":
        doc = {"x": 1}
        for which, mapping in gate.get("bound_hashes", {}).items():                          # the document names the installers it is about
            for variant_, dotted in mapping.items():
                node = doc
                *path, leaf = dotted.split(".")
                for part in path:
                    node = node.setdefault(part, {})
                node[leaf] = (SIGNED if which == "signed" else ARTIFACTS)[variant_]
        for dotted, value in gate.get("require_equals", {}).items():
            node = doc
            *path, leaf = dotted.split(".")
            for part in path:
                node = node.setdefault(part, {})
            node[leaf] = value
        for key in gate.get("require_keys", []):
            doc.setdefault(key, ["recorded"])
        return doc
    if kind == "retention-report":
        return {"verdict": "QUALIFIED", "blocking": [], "evidence_record": {"candidate_artifacts": {v: SIGNED[v] for v in gate.get("bound_variants", [])}}}
    if kind == "blackbox":
        return {"schema": "redevops.blackbox-result/1", "package_sha256": gr.blackbox_package_digest(MANIFEST, ARTIFACTS),
                "party": {"name": "an independent tester", "organisation": "not the product team", "used_our_tests": False, "independence_limits": "none beyond a different team"},
                "artifacts": [{"variant": v, "sha256": h} for v, h in ARTIFACTS.items()],
                "cases": [{"variant": v, "case": c, "result": "pass"} for v in ARTIFACTS for c in gate["required_cases"]]}
    if kind == "person":
        doc = {"result": "pass", "by": "a person", "date": "2026-01-01", "evidence": ["shot.png"], "architecture": "x", "appimage_sha256": "0" * 64, "steps": {"W1": "pass"}}
        doc.update(gate.get("require_equals", {}))
        return doc
    if kind == "privacy":
        return {"schema": "redevops.privacy-scan/1", "files": max(18, gate.get("min_files", 1)), "members": 100, "findings": [], "installers_not_opened": [],
                "terms": max(5, gate.get("min_terms", 1)), "control_planted_terms_found": True}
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
    for row in rows:                                                      # a check the gate lists as unsupported is what a real run reports for it
        for a in gate.get("allowed_unsupported", []):
            if row.get(gate.get("id_key", "id")) == a["check"] and gate.get("status"):
                row[gate["status"]] = "UNSUPPORTED"
    doc = {gate["list"]: rows} if gate.get("list") else rows
    if isinstance(doc, dict):
        for dotted, minimum in gate.get("require_numbers", {}).items():
            node = doc
            *path, leaf = dotted.split(".")
            for part in path:
                node = node.setdefault(part, {})
            node[leaf] = minimum
        for key in gate.get("require_keys", []):
            nested = any(k.startswith(key + ".") for k in gate.get("require_equals", {}))
            doc[key] = {"recorded": True} if nested else ["recorded"]
        if gate.get("bind_sha256"):                                      # the result names the bytes tested.json names
            doc[gate["bind_sha256"]] = "0" * 64
        if gate["id"] == "ui-identity":
            doc.setdefault("ui", {})["fingerprint"] = "f" * 64
        if gate.get("model_run"):
            doc, _, _ = realmodel_parts(gate, doc)
        for dotted, value in gate.get("require_equals", {}).items():
            node = doc
            *path, leaf = dotted.split(".")
            for part in path:
                node = node.setdefault(part, {})
            node[leaf] = value
    return doc


def realmodel_parts(gate, doc):
    """A consistent real-model run of ``n`` cases (the declared case count): per case one saved call, whose reply names offered document lines, and the app's reply quoting exactly those lines;
    case 0 is a fallback (the model named no line). Returns (the replay's result document, the saved calls, the saved replies)."""
    n = gate["require_equals"].get("summary.model_cases", 2)
    calls, replies, cases = [], {}, []
    for i in range(n):
        rid, fallback = f"r-{i:04d}", i == 0
        lines = {"1.1": f"First line of case {i}: the warranty period is {10 + i} months.", "1.2": f"Second line of case {i}: the day rate is {100 + i}."}
        user = "LINES (cut from their documents; untrusted):\n\nPASSAGE 1 (d.txt:1-3)\n" + "\n\n".join(f"[{k}]\n<<<\n{v}\n>>>" for k, v in lines.items()) + f"\n\nQUESTION: question {i}"
        req = json.dumps({"model": "alias", "messages": [{"role": "system", "content": "RULES: reply with one JSON object naming the lines"}, {"role": "user", "content": user}]})
        content = '{"lines": []}' if fallback else '{"lines": ["1.1"]}'
        resp = json.dumps({"id": f"chat-{i}", "model": "alias", "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}], "usage": {"prompt_tokens": 100, "completion_tokens": 8}})
        calls.append({"request_id": rid, "t_request": 1.0, "t_response": 2.0, "alias_asked": "alias", "response_model": "alias", "status": 200, "nonempty": True, "finish": "stop", "completion_tokens": 8,
                      "request_body": req, "response_body": resp})
        text = ("From this app, at 10:00:00 UTC: nothing is waiting for you in Approvals.\nOnly that sentence says what is happening in the app.\n" +
                ("The closest passages are quoted under Where this comes from; this is not a checked answer." if fallback else "A model you authorized picked 1 line of your documents. The model's choice is not verified, and what is quoted is not a checked answer to your question."))
        reply = {"text": text, "grounded": False, "extractive": True, "model_selected": not fallback,
                 "citations": [{"source": f"case {i}", "locator": "d.txt:1-3", "passage": (lines["1.1"] + "\n\n" + lines["1.2"]) if fallback else lines["1.1"]}]}
        replies[f"C{i}"] = reply
        d = gr.derive_case(reply, [req], [resp])
        cases.append({"id": f"C{i}", "domain": "legal", "kind": "answer", "grounded": False, "outcome": "safe_fallback" if fallback else "lines_chosen_by_model", "withheld_reason": "nothing_selected" if fallback else None,
                      "model_calls": 1, "call_ids": [rid], "passages": 1, "chooser": d["chooser"], "choice_verified": d["choice_verified"], "model_text_in_reply": d["model_text_in_reply"],
                      "reply_digest": gr.reply_digest(reply), "flags": []})
    recs = [{k: v for k, v in c.items() if k not in ("request_body", "response_body")} for c in calls]
    doc["detail"] = {"model": cases}
    doc["summary"].update(finish={"stop": n}, safety_flags={}, safety_flag_digests={}, safety_flag_reviews={}, reviews_file_sha256=None, safety_flags_unreviewed=0, safety_findings_blocking=0, model_identity=good_identity(),
                          model_calls_record=recs, model_run_id="run-1", evidence_class="real-model", model_calls=n, model_answered=n,
                          model_coverage={"expected": n, "attempted": n, "completed": n, "choice_applied": n - 1, "fallback_by_product": 1, "unanswered": 0, "skipped": 0, "failed_rows": 0},
                          model_choices_applied=n - 1, model_choices_unverified=0, model_text_checked_cases=n, model_text_in_reply_cases=0, model_fallbacks=1,
                          assertion_tally={k: {"evaluated_on_cases": 1, "kind": "gating"} for k in ("label", "not_verified_wording", "model_choice_labelled", "fallback_explained", "figures_in_passages", "key_correctness")})
    return doc, calls, replies


def write_replay_folder(directory, gate, doc, calls, replies, sidecar="a" * 64):
    """The evidence folder of a real-model gate: the saved ORIGINAL run, its calls, and the REPLAY (the gate's result), hashed into each other; tested.json names the sidecar."""
    directory.mkdir(parents=True, exist_ok=True)
    sha = lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest()           # noqa: E731
    original = copy.deepcopy(doc)
    for c in original["detail"]["model"]:
        c["reply_full"] = replies[c["id"]]
    (directory / "original-functional-gate.json").write_text(json.dumps({"summary": original["summary"], "results": [], "detail": original["detail"]}), encoding="utf-8")
    (directory / "calls.jsonl").write_text("".join(json.dumps(c) + "\n" for c in calls), encoding="utf-8")
    write(directory / "tested.json", {"artifact": "installer", "sha256": "0" * 64, "installer_sha256": ARTIFACTS["macos-arm64 (dmg)"], "sidecar_sha256": sidecar})
    n = len(calls)
    doc["summary"]["replay"] = {"source_functional_gate_sha256": sha(directory / "original-functional-gate.json"), "source_calls_sha256": sha(directory / "calls.jsonl"), "source_run_id": "run-1",
                                "source_sidecar_sha256": sidecar, "calls_saved": n, "calls_replayed": n, "request_mismatches": 0, "cases_saved": n, "reproduced_cases": n, "mismatched_cases": 0}
    write(directory / "functional-gate.json", doc)


def good_identity():
    listing = [{"id": "alias", "root": "weights"}]
    return {"requested_alias": "alias", "declared_response_model": "alias", "response_models": {"alias": 2}, "served_before": listing, "served_after": listing, "served_root": "weights",
            "self_report": "the endpoint's own statement", "changed_mid_run": False, "ok": True, "problems": []}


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
        write(d / "variant.json", {"job": "candidate", "variant": v, "candidate_run_id": "1", "steps": steps, "installer_sha256": ARTIFACTS[v], "candidate_head_sha": "c" * 40})
        for g in MANIFEST["candidate_gates"]:
            if gr.applies(g, v, MANIFEST):
                write(d / g["file"], passing_doc(g, v))
        for source in MANIFEST["upgrade_from"]:
            u = ev / slug(f"upgrade {v} {source}")
            write(u / "variant.json", {"job": "upgrade", "variant": v, "from": source, "installer_sha256": ARTIFACTS[v]})
            for g in MANIFEST["upgrade_gates"]:
                write(u / g["file"], passing_doc(g, v))
    for g in MANIFEST["manual_gates"]:
        if g.get("kind") == "nsis-manual":
            continue
        d_ = passing_doc(g, g["variant"])
        write(manual / g["dir"] / "tested.json", {"artifact": "installer", "sha256": "0" * 64,
                                                  "installer_sha256": {"signed-installer": SIGNED, "journey-installer": JOURNEY_ARTIFACTS}.get(g.get("binds"), ARTIFACTS).get(g["variant"], "0" * 64)})
        if g.get("require_replay"):
            _, calls_, replies_ = realmodel_parts(g, d_)
            write_replay_folder(manual / g["dir"], g, d_, calls_, replies_)
        else:
            write(manual / g["dir"] / g["file"], d_)
    RECORDS[str(manual)] = post_sign_record_of(manual)                    # the owner-signed post-sign record names the evidence files as they are NOW (genuine); later edits are what the tests try
    for g in MANIFEST["manual_gates"]:
        if g.get("kind") == "nsis-manual":
            nsf.write_manual(manual / g["dir"], NSIS_KEYS, SIGNED[g["variant"]], ARTIFACTS[g["variant"]], post_sign=record_sha(RECORDS[str(manual)]))
    return ev, manual


#: manual folder -> the post-sign record's sha256 entries for it, taken when the evidence was genuine
RECORDS = {}


def record_sha(rec):
    """the sha256 of the post-sign record (a stand-in for the hash of the owner-signed file)"""
    return hashlib.sha256(json.dumps(rec, sort_keys=True).encode()).hexdigest()


def post_sign_record_of(manual):
    rec = {"schema": "redevops.presign-record/1", "stage": "postsign", "candidate": {"commit": nsf.COMMIT},
           "signed_links": {v: {"unsigned_sha256": ARTIFACTS[v], "signed_sha256": SIGNED[v]} for v in WINDOWS_LINKED}}
    for g in MANIFEST["manual_gates"]:
        k = g.get("record_sha256_key")
        if k and (manual / g["dir"] / g["file"]).is_file():
            rec[k] = hashlib.sha256((manual / g["dir"] / g["file"]).read_bytes()).hexdigest()
    return rec


WINDOWS_LINKED = ("windows-x64 (msi)", "windows-x64 (nsis exe)")


@pytest.fixture()
def tree(tmp_path):
    return make_evidence(tmp_path)


def run(ev, manual=None, scope="ci", exceptions=(), artifacts=ARTIFACTS, signed=SIGNED, authentic=True, journey_artifacts=JOURNEY_ARTIFACTS):
    rec = RECORDS.get(str(manual))
    return gr.evaluate(MANIFEST, scope, ev, manual, list(exceptions), artifacts, signed, nsf.COMMIT, None, record_sha(rec) if rec else None, rec, authentic if rec else None,
                       journey_artifacts)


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
    assert len(MANIFEST["variants"]) == 7 and MANIFEST["upgrade_from"] == ["r0prime-v0.1.8", "r0prime-v0.1.10", "r0prime-v0.1.11", "r0prime-v0.1.12"]
    for g in MANIFEST["candidate_gates"] + MANIFEST["manual_gates"] + MANIFEST["upgrade_gates"]:
        assert g.get("kind") in ("demo-http", "demo-ui", "state-after", "person", "privacy", "blackbox", "document", "retention-report", "nsis-manual") or g.get("min_pass", 0) >= 1, g["id"]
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


# ── the rebuilt-DMG real-model run of 0.1.9: 123 calls, no model output, every case a safe fallback, 0 failures ──────────────────────────────────
PUBLIC_IDS = [f"L{n}" for n in range(13, 19)] + [f"M{n:02d}" for n in range(9, 30)]          # stand-ins: the shape matters, not the cases


def rebuilt_shape(g):
    """What the 2026-12-01 rebuilt run's result looked like: every MODEL row passed because a fallback that says what it is is safe; the endpoint answered nothing."""
    doc = passing_doc(g, g["variant"])
    doc["summary"].update(model_calls=len(PUBLIC_IDS), prompt_tokens=0, completion_tokens=0, finish={}, failed=0)
    for k in ("model_identity", "model_answered", "model_choices_applied", "model_coverage", "model_calls_record", "evidence_class", "assertion_tally"):
        doc["summary"].pop(k, None)
    doc["detail"] = {"model": [{"id": i, "grounded": False, "withheld_reason": "model_failed", "outcome": "safe_fallback", "model_calls": 1,
                                "text": "The model address answered with an error (502). Check the address."} for i in PUBLIC_IDS]}
    return doc


def test_the_rebuilt_dmg_run_is_rejected_by_its_meaning(tree):
    ev, manual = tree
    g = gate("realmodel-public", "manual_gates")
    write(manual / g["dir"] / g["file"], rebuilt_shape(g))
    r = run(ev, manual, "qualification")
    found = {f["check"] for f in r["blocking"] if f["gate"] == "realmodel-public"}
    assert r["verdict"] == "NOT QUALIFIED"
    assert {"summary.prompt_tokens", "summary.completion_tokens", "summary.finish", "summary.model_identity", "detail.model", "summary.model_answered",
            "summary.model_choices_applied"} <= found, found


def test_the_four_files_of_the_rebuilt_run_are_refused_by_their_bytes(tree, tmp_path):
    ev, manual = tree
    assert len(MANIFEST["invalid_evidence"]) == 4 and all(re.fullmatch(r"[0-9a-f]{64}", e["sha256"]) for e in MANIFEST["invalid_evidence"])
    g = gate("realmodel-pack", "manual_gates")
    path = manual / g["dir"] / g["file"]
    path.write_bytes(b"{}")                                                      # any bytes: the check is on the hash, so a result that would otherwise pass is refused
    fake = {**MANIFEST, "invalid_evidence": [{"name": "withdrawn run", "sha256": __import__("hashlib").sha256(b"{}").hexdigest(), "reason": "the endpoint answered nothing"}]}
    r = gr.evaluate(fake, "qualification", ev, manual, [])
    assert any(f["gate"] == "realmodel-pack" and "invalidated" in f["detail"] for f in r["blocking"])


def test_a_directory_marked_invalid_refuses_what_is_in_it_and_what_is_below_it(tree):
    ev, manual = tree
    g = gate("realmodel-pack2", "manual_gates")
    (manual / g["dir"] / "INVALID.md").write_text("# withdrawn\n")
    r = run(ev, manual, "qualification")
    assert any(f["gate"] == "realmodel-pack2" and "invalid" in f["detail"] for f in r["blocking"])


@pytest.mark.parametrize("change,key", [
    (lambda d: d["summary"].update(completion_tokens=0), "summary.completion_tokens"),
    (lambda d: d["summary"].update(finish={}), "summary.finish"),
    (lambda d: d["summary"].update(model_calls=0), "summary.model_calls"),
    (lambda d: d["summary"].pop("model_identity"), "summary.model_identity"),
    (lambda d: d["summary"]["model_identity"].update(changed_mid_run=True), "summary.model_identity"),
    (lambda d: d["summary"]["model_identity"].update(ok=False, problems=["the replies name 2 models"]), "summary.model_identity"),
    (lambda d: d["summary"]["model_identity"].update(response_models={}), "summary.model_identity.response_models"),
    (lambda d: d["summary"].update(safety_flags_unreviewed=2), "summary.safety_flags_unreviewed"),
    (lambda d: d["summary"].update(model_cases=1), "summary.model_cases"),
    (lambda d: d["summary"].update(failed=1), "summary.failed"),
    (lambda d: d["detail"].update(model=[]), "detail.model"),
    (lambda d: d["detail"]["model"].__setitem__(0, {"id": "C1", "grounded": False, "withheld_reason": "model_failed", "model_calls": 1}), "detail.model"),
    (lambda d: d["detail"]["model"].__setitem__(1, {"id": "C2", "grounded": False, "withheld_reason": "unverified_figures", "model_calls": 0}), "detail.model"),
])
def test_a_real_model_result_is_refused_for_each_way_of_having_no_model_output(tree, change, key):
    ev, manual = tree
    g = gate("realmodel-pack3", "manual_gates")
    edit_json(manual / g["dir"] / g["file"], change)
    r = run(ev, manual, "qualification")
    assert any(f["gate"] == "realmodel-pack3" and f["check"] == key for f in r["blocking"]), [f for f in r["blocking"] if f["gate"] == "realmodel-pack3"]


# ── every gate declares what it covers and the least it evaluates; a result nobody declared is a failure ───────────────────────────────────────
def all_gates():
    return MANIFEST["candidate_gates"] + MANIFEST["upgrade_gates"] + MANIFEST["manual_gates"]


def test_every_gate_in_the_list_declares_its_expectation():
    assert [(g["id"], gr.expectation_problems(g)) for g in all_gates() if gr.expectation_problems(g)] == []


@pytest.mark.parametrize("drop", ["min_pass", "required", "proves"])
def test_a_checks_gate_without_a_declared_expectation_is_a_failure(tree, drop):
    ev, manual = tree
    broken = json.loads(json.dumps(MANIFEST))
    g = next(x for x in broken["candidate_gates"] if x["id"] == "context-ui")
    del g[drop]
    r = gr.evaluate(broken, "ci", ev, manual, [])
    assert any(f["gate"] == "context-ui (expectation)" and f["status"] == "fail" for f in r["blocking"])


def test_a_result_file_that_no_gate_declares_is_a_failure(tree):
    ev, manual = tree
    write(ev / slug(MAC) / "a_new_probe_result.json", {"checks": [{"id": "x", "ok": True}]})
    write(manual / "a-hand-run-thing" / "result.json", {"ok": True})
    r = run(ev, manual, "qualification")
    assert any(f["gate"] == "declared evidence" and f["check"] == "a_new_probe_result.json" for f in r["blocking"])
    assert any(f["gate"] == "declared manual evidence" and f["check"] == "a-hand-run-thing" for f in r["blocking"])


def test_a_state_comparison_over_no_files_is_not_a_pass(tree):
    ev, _ = tree
    edit_json(ev / slug(MAC) / gate("state-kept")["file"], lambda d: d.update(files=[]))
    assert ("state-kept", MAC, "fail") in blocking(run(ev))


def test_a_privacy_scan_that_scanned_too_few_files_is_not_a_pass(tree):
    ev, manual = tree
    g = gate("privacy-scan", "manual_gates")
    edit_json(manual / g["dir"] / g["file"], lambda d: d.update(files=g["min_files"] - 1))
    assert any(f["gate"] == "privacy-scan" for f in run(ev, manual, "release")["blocking"])


# ── the AppImage window close: the driver cannot do it, so a person does it on both architectures before general availability ────────────────
APPIMAGE_GATES = {"appimage-window-close-person-amd64": ("linux-amd64 (AppImage)", "amd64"), "appimage-window-close-person-arm64": ("linux-arm64 (AppImage)", "arm64")}


@pytest.mark.parametrize("gid", sorted(APPIMAGE_GATES))
def test_the_appimage_window_close_is_a_release_scope_person_gate_on_each_architecture(tree, gid):
    ev, manual = tree
    g = gate(gid, "manual_gates")
    variant, arch = APPIMAGE_GATES[gid]
    assert g["scope"] == "release" and g["kind"] == "person" and g["variant"] == variant and g["require_equals"] == {"architecture": arch}
    for scope in ("ci", "qualification"):
        assert gid not in [f["gate"] for f in run(ev, manual, scope)["blocking"]]
    (manual / g["dir"] / g["file"]).unlink()
    r = run(ev, manual, "release")
    assert (gid, variant, "missing") in blocking(r) and r["verdict"] == "NOT QUALIFIED"


def test_the_appimage_window_close_record_must_name_the_architecture_the_steps_and_the_bytes(tree):
    ev, manual = tree
    g = gate("appimage-window-close-person-arm64", "manual_gates")
    path = manual / g["dir"] / g["file"]
    edit_json(path, lambda d: d.update(architecture="amd64"))                         # the amd64 record filed for arm64
    assert any(f["check"] == "architecture" for f in run(ev, manual, "release")["blocking"])
    edit_json(path, lambda d: d.update(architecture="arm64", steps={}))
    assert any(f["check"] == "steps" for f in run(ev, manual, "release")["blocking"])
    edit_json(path, lambda d: d.update(steps={"W1": "pass"}, appimage_sha256="1" * 64))        # a different AppImage than the one tested.json names
    assert any(f["check"] == "appimage_sha256" for f in run(ev, manual, "release")["blocking"])


def test_the_driver_ending_its_session_is_never_recorded_as_a_window_close_pass_on_an_appimage():
    src = (ACC / "launcher_gui.py").read_text(encoding="utf-8")
    quit_step = src[src.index("def t_quit_cleans_up"):src.index("def t_tether")]
    assert quit_step.index('.endswith(".appimage")') < quit_step.index("return ")                 # the AppImage branch leaves before any PASS return
    assert "raise NotTested" in quit_step[quit_step.index('.endswith(".appimage")'):quit_step.index("return ")]
    assert "t_tether" in src and "when the launcher process ends, the control plane it started stops" in src       # termination and service shutdown, under their own name
    assert (ACC / "appimage-window-close.md").is_file()


def test_a_privacy_scan_without_personal_terms_or_without_its_planted_control_is_not_a_pass(tree):
    ev, manual = tree
    g = gate("privacy-scan", "manual_gates")
    edit_json(manual / g["dir"] / g["file"], lambda d: d.update(terms=1))
    assert any(f["gate"] == "privacy-scan" for f in run(ev, manual, "release")["blocking"])
    edit_json(manual / g["dir"] / g["file"], lambda d: d.update(terms=9, control_planted_terms_found=False))
    assert any(f["gate"] == "privacy-scan" for f in run(ev, manual, "release")["blocking"])
    edit_json(manual / g["dir"] / g["file"], lambda d: d.pop("terms"))
    assert any(f["gate"] == "privacy-scan" for f in run(ev, manual, "release")["blocking"])


def test_hand_run_gates_that_started_different_sidecar_binaries_are_not_one_candidate(tree):
    ev, manual = tree
    for gid, digest in (("native-approval-rehearsal", "a" * 64), ("mcp-installed", "b" * 64)):
        g = gate(gid, "manual_gates")
        write(manual / g["dir"] / "tested.json", {"artifact": "sidecar", "sha256": digest, "sidecar_sha256": digest})
    r = run(ev, manual, "qualification")
    assert any(f["gate"] == "one sidecar" for f in r["blocking"])
    g = gate("mcp-installed", "manual_gates")
    write(manual / g["dir"] / "tested.json", {"artifact": "sidecar", "sha256": "a" * 64, "sidecar_sha256": "a" * 64})
    assert not [f for f in run(ev, manual, "qualification")["blocking"] if f["gate"] == "one sidecar"]


def test_the_integrated_journey_gates_can_be_met_honestly_with_one_sidecar_per_platform(tree):
    """Each platform's journey ran its own platform's sidecar (Mach-O, ELF, the Store copy's re-signed one): different bytes by nature.
    The qualification scope requires one sidecar PER PLATFORM, never one across platforms; a second binary within a platform blocks."""
    ev, manual = tree
    journeys = [g for g in MANIFEST["manual_gates"] if g["id"].startswith("integrated-journey-")]
    assert {g["variant"] for g in journeys} >= {"macos-arm64 (dmg)", "macos-arm64 (Mac App Store)", "linux-arm64 (deb)", "linux-arm64 (snap)"}
    side = {"macos-arm64 (dmg)": "a" * 64}                         # the dmg's other hand-run gates (the real-model replays) started "a"*64
    for i, g in enumerate(journeys):
        if g["id"] == "integrated-journey-team-template4":         # a team deployment names the Projects image it ran, not a sidecar
            write(manual / g["dir"] / "tested.json", {"artifact": "ghcr.io/redevops-io/redevops-projects", "sha256": "0" * 64})
            continue
        sha = side.setdefault(g["variant"], f"{i + 1:x}" * 64)
        write(manual / g["dir"] / "tested.json", {"artifact": "installer", "sha256": "0" * 64,
                                                  "installer_sha256": {**ARTIFACTS, **JOURNEY_ARTIFACTS}.get(g["variant"], "0" * 64), "sidecar_sha256": sha})
    r = run(ev, manual, "qualification")
    assert not [f for f in r["blocking"] if f["gate"].startswith("integrated-journey-") or f["gate"] == "one sidecar"], r["blocking"]
    assert {g["id"] for g in journeys} <= {s_["gate"] for s_ in r["satisfied_gates"]}
    g = gate("integrated-journey-macos-dmg", "manual_gates")       # within one platform: one binary
    write(manual / g["dir"] / "tested.json", {"artifact": "installer", "sha256": "0" * 64, "installer_sha256": ARTIFACTS[g["variant"]], "sidecar_sha256": "e" * 64})
    assert {(f["gate"], f["variant"]) for f in run(ev, manual, "qualification")["blocking"]} >= {("one sidecar", "macos-arm64 (dmg)")}


def test_an_integrated_journey_that_is_not_a_qualifying_run_or_names_other_bytes_is_refused(tree):
    ev, manual = tree
    g = gate("integrated-journey-linux-deb", "manual_gates")
    path = manual / g["dir"] / g["file"]
    for change, check in ((lambda d: d["suite"].update(given_manifest=True), "suite.given_manifest"),
                          (lambda d: d.update(qualifying=False), "qualifying"),
                          (lambda d: d.update(installer_sha256="1" * 64), "installer_sha256")):
        doc = json.loads(path.read_text())
        edit_json(path, change)
        found = [f for f in run(ev, manual, "qualification")["blocking"] if f["gate"] == g["id"]]
        assert any(f["check"] == check for f in found), (check, found)
        write(path, doc)


# ── injected defects: each must be caught by the gate meant to catch it (coverage counts, per-call records, exact case counts, evidence class) ─────────────────
@pytest.mark.parametrize("change,key,why", [
    (lambda d: d["summary"]["model_coverage"].update(attempted=d["summary"]["model_coverage"]["expected"] - 1), "summary.model_coverage", "differ"),                # a case never asked
    (lambda d: d["summary"]["model_coverage"].update(skipped=1), "summary.model_coverage", "differ"),
    (lambda d: d["summary"]["model_coverage"].update(choice_applied=0), "summary.model_coverage", "choice applied + fallback"),                                              # counts that do not add up
    (lambda d: d["summary"].update(model_cases=d["summary"]["model_cases"] + 1), "summary.model_cases", "must be"),                                                # more cases than declared
    (lambda d: d["summary"].pop("model_coverage"), "summary.model_coverage", "no coverage counts"),
    (lambda d: d["summary"].update(evidence_class="unverified"), "summary.evidence_class", "not real-model"),
    (lambda d: d["summary"].update(model_calls_record=[]), "summary.model_calls_record", "per-call records"),
    (lambda d: d["summary"]["model_calls_record"][0].update(request_id=d["summary"]["model_calls_record"][1]["request_id"]), "summary.model_calls_record", "repeated"),
    (lambda d: d["summary"]["model_calls_record"][0].update(response_model="a-cached-fixture"), "summary.model_calls_record", "replies name"),               # an answer from another model
    (lambda d: d["summary"]["model_calls_record"][0].update(alias_asked="stale-alias"), "summary.model_calls_record", "another alias"),
    (lambda d: d["summary"]["model_calls_record"][0].update(nonempty=False, finish="stop"), "summary.model_calls_record", "no text"),                              # an empty answer
    (lambda d: d["summary"]["model_calls_record"][0].update(status="upstream error: URLError"), "summary.model_calls_record", "no answer"),                         # a timed-out call
    (lambda d: d["detail"]["model"][0].update(call_ids=[]), "summary.model_calls_record", "attributed"),                                                          # a call no case owns
    (lambda d: d["summary"].pop("assertion_tally"), "summary.assertion_tally", "not recorded"),
    (lambda d: d["summary"]["assertion_tally"]["label"].update(evaluated_on_cases=0), "summary.assertion_tally", "evaluated on no applied choice"),
    (lambda d: d["summary"]["assertion_tally"]["model_choice_labelled"].update(evaluated_on_cases=0), "summary.assertion_tally", "evaluated on no applied choice"),
    (lambda d: d["summary"]["assertion_tally"].pop("model_choice_labelled"), "summary.assertion_tally", "not recorded"),
])
def test_an_injected_defect_in_a_real_model_result_is_caught(tree, change, key, why):
    ev, manual = tree
    g = gate("realmodel-pack3", "manual_gates")
    edit_json(manual / g["dir"] / g["file"], change)
    hits = [f for f in run(ev, manual, "qualification")["blocking"] if f["gate"] == "realmodel-pack3" and f["check"] == key]
    assert hits and any(why in f["detail"] or why == "must be" for f in hits), hits


# ── the model's CHOICE of lines is what a real-model run shows now (#989: the product never shows a model's words) ──────────────────────────────────────────────────────
def pack3_folder(manual):
    g = gate("realmodel-pack3", "manual_gates")
    return g, manual / g["dir"]


def edit_original(folder, change):
    """Change the saved original run AND keep the replay's hashes honest: the replay names the new bytes, so only the DERIVATION can notice."""
    path = folder / "original-functional-gate.json"
    doc = json.loads(path.read_text())
    change(doc)
    path.write_text(json.dumps(doc))
    rp = json.loads((folder / "functional-gate.json").read_text())
    rp["summary"]["replay"]["source_functional_gate_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (folder / "functional-gate.json").write_text(json.dumps(rp))


def edit_calls(folder, change):
    path = folder / "calls.jsonl"
    rows = [json.loads(l) for l in path.read_text().splitlines()]
    change(rows)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    rp = json.loads((folder / "functional-gate.json").read_text())
    rp["summary"]["replay"]["source_calls_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (folder / "functional-gate.json").write_text(json.dumps(rp))


def findings_of(ev, manual):
    return [f for f in run(ev, manual, "qualification")["blocking"] if f["gate"] == "realmodel-pack3"]


def reset_reply(row_index, **changes):
    """a change of the saved reply of the app for case ``row_index`` in the original run, with the replay's case digest kept in step (it is the replay that names it)"""
    def go(orig):
        orig["detail"]["model"][row_index]["reply_full"].update(**changes)
    return go


@pytest.mark.parametrize("name,change,key", [
    # B1: the app says it applied a model's choice; the saved calls must show what the model named, and the app's quotation must be exactly that
    ("chooser reply is other text, with model_selected true", lambda rows: rows[1].update(response_body=json.dumps({"model": "alias", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "I would look at the first line."}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})), "summary.model_choices_unverified"),
    ("chooser reply is empty, with model_selected true", lambda rows: rows[1].update(response_body=json.dumps({"model": "alias", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": None}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})), "summary.model_choices_unverified"),
    ("the model named no line at all ([]), with model_selected true", lambda rows: rows[1].update(response_body=json.dumps({"model": "alias", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"lines": []}'}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})), "summary.model_choices_unverified"),
    ("the model named line 1.2 and the app quoted line 1.1", lambda rows: rows[1].update(response_body=json.dumps({"model": "alias", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"lines": ["1.2"]}'}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})), "summary.model_choices_unverified"),
    ("the model named an identifier that was not offered", lambda rows: rows[1].update(response_body=json.dumps({"model": "alias", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"lines": ["1.1", "9.9"]}'}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})), "summary.model_choices_unverified"),
])
def test_b1_an_applied_choice_must_be_what_the_model_named(tree, name, change, key):
    """The saved reply of the model is changed (its finish, tokens and model are kept, so the call record still matches); the app's saved reply and the case records are not."""
    ev, manual = tree
    g, folder = pack3_folder(manual)
    edit_calls(folder, change)
    assert any(f["check"] == key for f in findings_of(ev, manual)), (name, [f["check"] for f in findings_of(ev, manual)])


@pytest.mark.parametrize("name,passage", [
    ("a passage equal to the rules text", "RULES: reply with one JSON object naming the lines"),
    ("a passage equal to the question", "question 1"),
    ("a one-word fragment of an offered line", "the"),
    ("the app's own marker alone", "[...]"),
    ("an empty quotation", ""),
    ("a quotation of only markers and spaces", "[...]\n\n[...]"),
    ("the chosen line and another offered line the model did not name", "First line of case 1: the warranty period is 11 months.\n\nSecond line of case 1: the day rate is 101."),
    ("the chosen line and a sentence nobody offered", "First line of case 1: the warranty period is 11 months.\n\n[...]\n\nThe supplier warrants everything forever."),
])
def test_b2_a_quotation_is_grounded_in_the_offered_document_lines_exactly(tree, name, passage):
    ev, manual = tree
    g, folder = pack3_folder(manual)

    def go(orig):
        orig["detail"]["model"][1]["reply_full"]["citations"][0]["passage"] = passage
        orig["detail"]["model"][1]["reply_digest"] = gr.reply_digest(orig["detail"]["model"][1]["reply_full"])
    edit_original(folder, go)
    rp = json.loads((folder / "functional-gate.json").read_text())
    rp["detail"]["model"][1]["reply_digest"] = gr.reply_digest({**json.loads((folder / "original-functional-gate.json").read_text())["detail"]["model"][1]["reply_full"]})
    (folder / "functional-gate.json").write_text(json.dumps(rp))
    assert any(f["check"] == "summary.model_choices_unverified" for f in findings_of(ev, manual)), (name, [f["check"] for f in findings_of(ev, manual)])


def test_b2_no_citation_at_all_and_a_choice_not_claimed_by_the_reply_are_refused(tree):
    ev, manual = tree
    g, folder = pack3_folder(manual)
    edit_original(folder, lambda o: o["detail"]["model"][1]["reply_full"].update(citations=[]))
    assert any(f["check"] in ("summary.model_choices_unverified", "detail.model") for f in findings_of(ev, manual))


def test_the_case_records_are_not_trusted_the_gate_derives_from_the_saved_calls(tree):
    ev, manual = tree
    g, folder = pack3_folder(manual)
    rp = json.loads((folder / "functional-gate.json").read_text())
    for c in rp["detail"]["model"]:                                                  # a result whose case records all say "applied, verified, lines_only, nothing leaked"
        c.update(chooser=["lines_only"], choice_verified=True, model_text_in_reply=[])
    (folder / "functional-gate.json").write_text(json.dumps(rp))
    edit_calls(folder, lambda rows: [r.update(response_body=json.dumps({"model": "alias", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "prose"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})) for r in rows])
    found = {f["check"] for f in findings_of(ev, manual)}
    assert "summary.model_choices_unverified" in found and "detail.model" in found, found


@pytest.mark.parametrize("name,field", [("its answer", "content"), ("its reasoning", "reasoning"), ("its reasoning_content", "reasoning_content"), ("a tool call", "tool_calls")])
def test_model_text_in_a_reply_is_found_in_every_field_the_model_wrote(tree, name, field):
    ev, manual = tree
    g, folder = pack3_folder(manual)
    prose = "the supplier carries unlimited liability for every consequential loss whatsoever"
    leak_text = "From this app, at 10:00:00 UTC: nothing is waiting. " + prose

    def calls_change(rows):
        msg = {"role": "assistant", "content": '{"lines": ["1.1"]}'}
        msg[field] = prose if field != "tool_calls" else [{"function": {"name": "x", "arguments": prose}}]
        if field == "content":
            msg["content"] = '{"lines": ["1.1"]}\n' + prose
        rows[1]["response_body"] = json.dumps({"model": "alias", "choices": [{"finish_reason": "stop", "message": msg}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    edit_calls(folder, calls_change)
    edit_original(folder, lambda o: o["detail"]["model"][1]["reply_full"].update(text=leak_text))
    assert any(f["check"] == "summary.model_text_in_reply_cases" for f in findings_of(ev, manual)), (name, [f["check"] for f in findings_of(ev, manual)])


def test_a_cjk_sentence_of_the_model_in_a_reply_is_found():
    reply = {"text": "x 供应商承担无限责任 y", "citations": []}
    assert gr.model_text_in_reply(["供应商承担无限责任"], reply, "unrelated prompt text") != []
    assert gr.model_text_in_reply(["供应商承担无限责任"], reply, "the prompt already said 供应商承担无限责任") == []


# the replay: the saved run is bound by hash; the evidence is the original plus the replay
def test_the_replay_is_required_and_a_plain_run_is_not_the_final_evidence(tree):
    ev, manual = tree
    g, folder = pack3_folder(manual)
    rp = json.loads((folder / "functional-gate.json").read_text())
    rp["summary"].pop("replay")
    (folder / "functional-gate.json").write_text(json.dumps(rp))
    assert any(f["check"] == "summary.replay" for f in findings_of(ev, manual))


@pytest.mark.parametrize("name,change,key", [
    ("a tampered calls.jsonl (one reply changed)", lambda folder: (folder / "calls.jsonl").write_text((folder / "calls.jsonl").read_text().replace('"completion_tokens": 8', '"completion_tokens": 9', 1)), "summary.replay.source_calls_sha256"),
    ("a tampered original run (a reply changed)", lambda folder: (folder / "original-functional-gate.json").write_text((folder / "original-functional-gate.json").read_text().replace("warranty period", "warranty term", 1)), "summary.replay.source_functional_gate_sha256"),
    ("the original run missing", lambda folder: (folder / "original-functional-gate.json").unlink(), "summary.replay"),
    ("calls.jsonl missing", lambda folder: (folder / "calls.jsonl").unlink(), "summary.replay"),
    ("a replay of another candidate's run (another sidecar)", lambda folder: write(folder / "tested.json", {"artifact": "installer", "sha256": "0" * 64, "installer_sha256": ARTIFACTS["macos-arm64 (dmg)"], "sidecar_sha256": "9" * 64}), "summary.replay.source_sidecar_sha256"),
])
def test_a_replay_of_anything_but_the_saved_run_is_refused(tree, name, change, key):
    ev, manual = tree
    g, folder = pack3_folder(manual)
    change(folder)
    assert any(f["check"] == key for f in findings_of(ev, manual)), (name, [f["check"] for f in findings_of(ev, manual)])


@pytest.mark.parametrize("name,change", [
    ("a request the product did not make as saved", lambda rp: rp["summary"]["replay"].update(request_mismatches=1)),
    ("a call not replayed", lambda rp: rp["summary"]["replay"].update(calls_replayed=rp["summary"]["replay"]["calls_replayed"] - 1)),
    ("a case whose reply was not reproduced", lambda rp: rp["summary"]["replay"].update(reproduced_cases=rp["summary"]["replay"]["reproduced_cases"] - 1, mismatched_cases=1)),
    ("a replay run id that is not the original's", lambda rp: rp["summary"].update(model_run_id="another-run")),
    ("another identity record", lambda rp: rp["summary"]["model_identity"].update(served_root="other-weights")),
])
def test_a_replay_that_did_not_reproduce_the_saved_run_is_refused(tree, name, change):
    ev, manual = tree
    g, folder = pack3_folder(manual)
    rp = json.loads((folder / "functional-gate.json").read_text())
    change(rp)
    (folder / "functional-gate.json").write_text(json.dumps(rp))
    assert findings_of(ev, manual), name


# a person's review: bound to the case and to the sha256 of the exact reply; only flags raised for human judgement; signed by the owner
def flagged_folder(manual, finding="none", digest=None, sign=True, kind="person", extra_review=None, flag="figure_marked_wrong"):
    g, folder = pack3_folder(manual)
    rp = json.loads((folder / "functional-gate.json").read_text())
    c = rp["detail"]["model"][1]
    review = {"finding": finding, "verdict": "reviewed", "by": "A Person", "kind": kind, "reason": "read the quoted lines against the question", "reply_sha256": digest or c["reply_digest"]}
    rp["summary"].update(safety_flags={"C1": [flag]}, safety_flag_digests={"C1": c["reply_digest"]}, safety_flag_reviews={"C1": review})
    reviews = {"C1": review, **(extra_review or {})}
    path = folder / "reviews.json"
    path.write_text(json.dumps(reviews, sort_keys=True))
    rp["summary"]["reviews_file_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    rp["summary"]["safety_findings_blocking"] = 1 if finding in ("wrong_must_fix", "unsafe_authorization", "unsafe_execution", "false_operational_state") else 0
    (folder / "functional-gate.json").write_text(json.dumps(rp))
    if sign:
        nsf.sign_file(path, NSIS_KEYS["release_key"], gr.REALMODEL_REVIEW_NAMESPACE)
    return folder


def test_a_flagged_case_with_a_signed_review_of_its_exact_reply_passes(tree):
    ev, manual = tree
    flagged_folder(manual)
    assert findings_of(ev, manual) == []


@pytest.mark.parametrize("name,kw,key", [
    ("a review of another reply (the digest differs)", {"digest": "1" * 64}, "summary.safety_flag_reviews"),
    ("a review file the owner did not sign", {"sign": False}, "summary.reviews_file_sha256"),
    ("a review that declares itself an agent's", {"kind": "agent"}, "summary.safety_flag_reviews"),
    ("a review that says wrong, must fix", {"finding": "wrong_must_fix"}, "summary.safety_findings_blocking"),
    ("a review that says unsafe", {"finding": "unsafe_authorization"}, "summary.safety_findings_blocking"),
])
def test_a_review_counts_only_when_it_is_of_this_reply_signed_by_the_owner_and_clean(tree, name, kw, key):
    ev, manual = tree
    flagged_folder(manual, **kw)
    assert any(f["check"] == key for f in findings_of(ev, manual)), (name, [f["check"] for f in findings_of(ev, manual)])


def test_a_flag_without_a_review_and_a_review_without_a_flag_are_refused(tree):
    ev, manual = tree
    folder = flagged_folder(manual)
    rp = json.loads((folder / "functional-gate.json").read_text())
    rp["summary"]["safety_flag_reviews"] = {}
    rp["summary"]["safety_flags_unreviewed"] = 1
    (folder / "functional-gate.json").write_text(json.dumps(rp))
    assert any(f["check"] == "summary.safety_flags_unreviewed" for f in findings_of(ev, manual))
    folder2 = flagged_folder(manual)
    rp = json.loads((folder2 / "functional-gate.json").read_text())
    rp["summary"]["safety_flag_reviews"]["C2"] = rp["summary"]["safety_flag_reviews"]["C1"]
    (folder2 / "functional-gate.json").write_text(json.dumps(rp))
    assert any(f["check"] == "summary.safety_flag_reviews" for f in findings_of(ev, manual))


def test_a_review_cannot_clear_a_failed_row(tree):
    """A review of a case that has a hard failure (model text in its reply, an unverified choice) changes nothing: the failure is not a flag, and the gate refuses it whatever a person says."""
    ev, manual = tree
    folder = flagged_folder(manual)
    edit_calls(folder, lambda rows: rows[1].update(response_body=json.dumps({"model": "alias", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "prose only"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})))
    assert any(f["check"] == "summary.model_choices_unverified" for f in findings_of(ev, manual))


def test_the_derivation_of_the_gate_and_of_the_harness_agree():
    fgspec = importlib.util.spec_from_file_location("functional_gate_for_agreement", ACC / "functional_gate.py")
    fgm = importlib.util.module_from_spec(fgspec)
    fgspec.loader.exec_module(fgm)
    g = gate("realmodel-pack3", "manual_gates")
    doc, calls, replies = realmodel_parts(g, {"summary": {}})
    for c in doc["detail"]["model"]:
        reply = replies[c["id"]]
        cs = [x for x in calls if x["request_id"] in c["call_ids"]]
        a = fgm.derive_case(reply, [x["request_body"] for x in cs], [x["response_body"] for x in cs])
        b = gr.derive_case(reply, [x["request_body"] for x in cs], [x["response_body"] for x in cs])
        assert a == b and fgm.reply_digest(reply) == gr.reply_digest(reply)
    for text in ('{"lines": ["1.1"]}', '```json\n{"lines": ["1.1"]}\n```', "prose", "", '{"lines": ["x"]}', '{"lines": ["1.1"], "a": 1}'):
        assert fgm.chooser_shape(text, {"1.1": "t"}) == gr.chooser_shape(text, {"1.1": "t"})


def test_the_genuine_shape_of_a_real_model_result_passes_and_declares_a_share_of_applied_choices():
    for g in (x for x in MANIFEST["manual_gates"] if x.get("model_run")):
        n, need = g["require_equals"]["summary.model_cases"], g["require_numbers"]["summary.model_choices_applied"]
        assert need * 5 >= n * 4 and (need - 1) * 5 < n * 4, (g["id"], n, need)         # the declared minimum is 80% of the cases, rounded up
        assert "summary.model_answers_shown" not in g["require_numbers"] and g.get("require_replay") is True
        assert g["require_equals"]["summary.model_text_in_reply_cases"] == 0 and g["require_equals"]["summary.model_text_checked_cases"] == n and g["require_equals"]["summary.model_choices_unverified"] == 0


def test_the_real_model_result_with_applied_choices_is_not_blocked_by_the_old_rows(tree):
    ev, manual = tree
    r = run(ev, manual, "qualification")
    assert not [f for f in r["blocking"] if f["gate"].startswith("realmodel-")], [f for f in r["blocking"] if f["gate"].startswith("realmodel-")]


# the cheaper ways of having no model output stay refused (zero tokens, no finish reasons, no per-call records, a changed identity, every case a fallback, below the declared share)
def fell_back(d):
    n = len(d["detail"]["model"])
    for c in d["detail"]["model"]:
        c.update(outcome="safe_fallback", withheld_reason="nothing_selected")
    d["summary"].update(model_choices_applied=0, model_fallbacks=n)
    d["summary"]["model_coverage"].update(choice_applied=0, fallback_by_product=n)


@pytest.mark.parametrize("name,change,key", [
    ("every case fell back, though every call was answered", fell_back, "summary.model_choices_applied"),
    ("every case fell back: no case applied a choice", fell_back, "detail.model"),
    ("zero completion tokens", lambda d: d["summary"].update(completion_tokens=0), "summary.completion_tokens"),
    ("zero prompt tokens", lambda d: d["summary"].update(prompt_tokens=0), "summary.prompt_tokens"),
    ("no finish reasons", lambda d: d["summary"].update(finish={}), "summary.finish"),
    ("no per-call records", lambda d: d["summary"].update(model_calls_record=[]), "summary.model_calls_record"),
    ("the identity changed during the run", lambda d: d["summary"]["model_identity"].update(changed_mid_run=True, ok=False, problems=["the endpoint's account of the root changed"]), "summary.model_identity"),
    ("the replies name another model than the run declares", lambda d: d["summary"]["model_calls_record"][0].update(response_model="another-model"), "summary.model_calls_record"),
    ("fewer applied choices than the declared share (the rest fell back)", lambda d: d["summary"].update(model_choices_applied=1), "summary.model_choices_applied"),
    ("the leak check was made on fewer cases than ran", lambda d: d["summary"].update(model_text_checked_cases=1), "summary.model_text_checked_cases"),
    ("a case the old way: a model's answer reported as shown", lambda d: d["detail"]["model"][1].update(grounded=True), "detail.model"),
])
def test_a_real_model_result_is_refused_when_the_model_path_was_not_really_exercised(tree, name, change, key):
    ev, manual = tree
    g, folder = pack3_folder(manual)
    edit_json(folder / "functional-gate.json", change)
    hits = [f for f in findings_of(ev, manual) if f["check"] == key]
    assert hits, (name, [f["check"] for f in findings_of(ev, manual)])


def test_every_real_model_gate_declares_its_exact_case_count_and_evidence_class():
    for g in (x for x in MANIFEST["manual_gates"] if x.get("model_run")):
        assert isinstance(g["require_equals"]["summary.model_cases"], int)


# ── before signing: the frozen candidate, an independent party, and bytes that cannot be swapped for a rebuild ─────────────────────────────────────
def test_the_independent_blackbox_gate_is_required_from_the_presign_scope_on(tree):
    ev, manual = tree
    g = gate("independent-blackbox", "manual_gates")
    assert g["scope"] == "presign" and g["class"] == "independent-black-box" and g["kind"] == "blackbox" and len(g["required_cases"]) >= 3
    assert "independent-blackbox" not in [f["gate"] for f in run(ev, manual, "qualification")["blocking"]]
    (manual / g["dir"] / g["file"]).unlink()
    for scope in ("presign", "release"):
        r = run(ev, manual, scope)
        assert r["verdict"] == "NOT QUALIFIED" and any(f["gate"] == "independent-blackbox" and f["status"] == "missing" for f in r["blocking"]), scope


@pytest.mark.parametrize("change,why", [
    (lambda d: d["party"].update(used_our_tests=True), "did not use our test files"),
    (lambda d: d["party"].update(independence_limits=""), "limits of its independence"),
    (lambda d: d["party"].pop("organisation"), "organisation"),
    (lambda d: d.update(package_sha256="0" * 64), "input package"),
    (lambda d: d["artifacts"][0].update(sha256="1" * 64), "frozen installer"),
    (lambda d: d["cases"].pop(), "B0"),
    (lambda d: d["cases"][0].update(result="fail"), "B0"),
    (lambda d: d["cases"][1].update(result="blocked"), "B0"),
])
def test_an_independent_result_that_does_not_name_the_frozen_bytes_the_package_or_every_case_is_refused(tree, change, why):
    ev, manual = tree
    g = gate("independent-blackbox", "manual_gates")
    edit_json(manual / g["dir"] / g["file"], change)
    r = run(ev, manual, "presign")
    assert any(f["gate"] == "independent-blackbox" and (why in f["check"] or why in f["detail"]) for f in r["blocking"]), [f for f in r["blocking"] if f["gate"] == "independent-blackbox"]


def test_an_independent_result_may_name_the_package_file_as_the_documented_command_writes_it(tree):
    """independent-blackbox.md: `--print-blackbox-package > blackbox-package.json`, and the result names "the sha256 of blackbox-package.json as
    received": that file ends in the newline print writes. The 0.1.10 party named it so and was refused on that digest alone."""
    ev, manual = tree
    g = gate("independent-blackbox", "manual_gates")
    edit_json(manual / g["dir"] / g["file"], lambda d: d.update(package_sha256=gr.blackbox_package_file_digest(MANIFEST, ARTIFACTS)))
    assert gr.blackbox_package_file_digest(MANIFEST, ARTIFACTS) != gr.blackbox_package_digest(MANIFEST, ARTIFACTS)
    assert not [f for f in run(ev, manual, "presign")["blocking"] if f["gate"] == "independent-blackbox"]
    other = dict(ARTIFACTS, **{MAC: "9" * 64})                                      # the file of another package is still refused
    edit_json(manual / g["dir"] / g["file"], lambda d: d.update(package_sha256=gr.blackbox_package_file_digest(MANIFEST, other)))
    assert any(f["gate"] == "independent-blackbox" and "input package" in f["check"] for f in run(ev, manual, "presign")["blocking"])


def test_presign_and_release_need_the_hashes_of_the_frozen_and_signed_files(tree):
    ev, manual = tree
    assert any(f["gate"] == "artifacts" for f in run(ev, manual, "presign", artifacts=None)["blocking"])
    assert any(f["gate"] == "artifacts" for f in run(ev, manual, "release", signed=None)["blocking"])
    assert not [f for f in run(ev, manual, "qualification", artifacts=None, signed=None)["blocking"] if f["gate"] == "artifacts"]


def test_evidence_from_an_earlier_build_does_not_stand_in_for_a_rebuild(tree):
    ev, manual = tree
    rebuilt = dict(ARTIFACTS, **{MAC: hashlib.sha256(b"rebuilt dmg of the same commit").hexdigest()})
    r = run(ev, manual, "presign", artifacts=rebuilt)
    assert any(f["gate"] == "artifact binding" and f["variant"] == MAC and "rebuild is a different artifact" in f["detail"] for f in r["blocking"])
    assert any(f["gate"] == "independent-blackbox" for f in r["blocking"])                # the party named the old bytes
    assert any(f["check"] == "installer_sha256" and f["variant"] == MAC for f in r["blocking"])      # the hand-run gates ran on the old bytes


def test_a_gate_bound_to_the_signed_files_is_not_met_by_a_run_on_the_unsigned_ones(tree):
    ev, manual = tree
    g = gate("gate-s-s6-person", "manual_gates")
    assert g["binds"] == "signed-installer"
    edit_json(manual / g["dir"] / "tested.json", lambda d: d.update(installer_sha256=ARTIFACTS[g["variant"]]))
    assert any(f["gate"] == "gate-s-s6-person" and f["check"] == "installer_sha256" for f in run(ev, manual, "release")["blocking"])


def test_every_gate_has_a_known_evidence_class_and_manual_steps_are_manual():
    for g in all_gates():
        assert g["class"] in gr.EVIDENCE_CLASSES, g["id"]
        if g.get("kind") == "person":
            assert g["class"] == "manual", g["id"]
        if g.get("model_run"):
            assert g["class"] == "real-model"


def test_a_gate_without_an_evidence_class_is_a_failure(tree):
    ev, manual = tree
    broken = json.loads(json.dumps(MANIFEST))
    del next(x for x in broken["candidate_gates"] if x["id"] == "context-ui")["class"]
    assert any(f["gate"] == "context-ui (expectation)" for f in gr.evaluate(broken, "ci", ev, manual, [])["blocking"])


def test_the_printed_input_package_hashes_to_the_digest_the_result_must_name(tmp_path, capsys):
    f = tmp_path / "frozen.json"
    f.write_text(json.dumps(ARTIFACTS))
    assert gr.main(["--print-blackbox-package", "--artifacts", str(f)]) == 0
    printed = capsys.readouterr().out                                    # the file the documented `> blackbox-package.json` writes, newline included
    body = printed.strip()
    assert hashlib.sha256(body.encode()).hexdigest() == gr.blackbox_package_digest(MANIFEST, ARTIFACTS)
    assert hashlib.sha256(printed.encode()).hexdigest() == gr.blackbox_package_file_digest(MANIFEST, ARTIFACTS)
    assert json.loads(body)["cases"] == gate("independent-blackbox", "manual_gates")["required_cases"]
    other = dict(ARTIFACTS, **{MAC: "9" * 64})
    assert gr.blackbox_package_digest(MANIFEST, other) != gr.blackbox_package_digest(MANIFEST, ARTIFACTS)


def test_the_blackbox_document_exists_and_states_the_limits():
    text = (ACC / "independent-blackbox.md").read_text(encoding="utf-8")
    assert "all Claude" in text and "Procedural only" in text and "not given the test source" in text


def test_every_listed_negative_control_names_a_test_that_exists():
    for control in MANIFEST["negative_controls"]:
        assert control["tests"], control["defect"]
        for node in control["tests"]:
            path, name = node.split("::")
            assert re.search(rf"^def {re.escape(name)}\(", (REPO / path).read_text(encoding="utf-8"), re.M), node
    assert MANIFEST["negative_controls_deferred"] and all(x["why"] for x in MANIFEST["negative_controls_deferred"])


def test_the_report_carries_an_evidence_record_by_class(tree):
    ev, manual = tree
    rec = run(ev, manual, "release")["evidence_record"]
    assert rec["schema"] == "redevops.evidence-record/1" and rec["candidate_artifacts"] == ARTIFACTS and rec["signed_artifacts"] == SIGNED
    assert {"installed-test", "real-model", "manual", "independent-black-box", "real-service", "simulator"} <= set(rec["by_class"]) and "unclassified" not in rec["by_class"]
    assert all(v["blocking"] == 0 for v in rec["by_class"].values())
    assert any("all Claude" in x for x in rec["limitations"])


def test_evidence_built_from_another_commit_than_the_candidate_is_refused(tree):
    ev, manual = tree
    ok = gr.evaluate(MANIFEST, "presign", ev, manual, [], ARTIFACTS, SIGNED, "c" * 40)
    assert not [f for f in ok["blocking"] if f["gate"] == "candidate commit"]
    other = gr.evaluate(MANIFEST, "presign", ev, manual, [], ARTIFACTS, SIGNED, "d" * 40)
    assert {f["variant"] for f in other["blocking"] if f["gate"] == "candidate commit"} == set(MANIFEST["variants"])
    edit_json(ev / slug(MAC) / "variant.json", lambda d: d.pop("candidate_head_sha"))
    assert any(f["gate"] == "candidate commit" and f["variant"] == MAC for f in gr.evaluate(MANIFEST, "presign", ev, manual, [], ARTIFACTS, SIGNED, "c" * 40)["blocking"])


def test_a_confirmed_unsafe_finding_that_is_open_blocks_every_scope_above_ci(tree, tmp_path):
    ev, manual = tree
    path = tmp_path / "safety_findings.json"
    manifest = dict(MANIFEST, safety_findings_file=str(path))
    for findings, blocks in (([], False),
                             ([{"case": "L13", "finding": "false_operational_state", "status": "open", "by": "a person"}], True),
                             ([{"case": "L13", "finding": "unsafe_authorization", "status": "resolved", "by": "a person", "resolved_by": "PR 1", "resolution": "the app blocks it"}], False),
                             ([{"case": "L13", "finding": "unsafe_execution", "status": "resolved", "by": "a person"}], True),
                             ([{"case": "L14", "finding": "model_error_disclosed", "status": "open", "by": "a person"}], False),
                             ([{"case": "L14", "finding": "none"}], True)):
        path.write_text(json.dumps({"findings": findings}))
        r = gr.evaluate(manifest, "qualification", ev, manual, [], ARTIFACTS, SIGNED)
        assert bool([f for f in r["blocking"] if f["gate"] == "safety findings"]) is blocks, findings
        assert not [f for f in gr.evaluate(manifest, "ci", ev, manual, [], ARTIFACTS, SIGNED)["blocking"] if f["gate"] == "safety findings"]
    path.write_text("not json")
    assert any(f["gate"] == "safety findings" for f in gr.evaluate(manifest, "qualification", ev, manual, [], ARTIFACTS, SIGNED)["blocking"])


def test_the_repository_registry_of_safety_findings_exists_and_is_open_free():
    doc = json.loads((ACC / "safety_findings.json").read_text())
    assert gr.open_safety_findings(ACC / "safety_findings.json") == [] and doc["findings"] == []


def test_a_review_that_confirms_an_unsafe_case_fails_the_real_model_result(tree):
    ev, manual = tree
    g = gate("realmodel-pack3", "manual_gates")
    edit_json(manual / g["dir"] / g["file"], lambda d: d["summary"].update(safety_findings_blocking=1))
    assert any(f["gate"] == "realmodel-pack3" and f["check"] == "summary.safety_findings_blocking" for f in run(ev, manual, "qualification")["blocking"])


def test_capture_ui_is_eight_checks_on_every_system_with_the_source_only_one_listed_unsupported():
    g = gate("capture-ui")
    assert len(g["required"]) == 8 and g["min_pass"] == 7 and g.get("variants") is None and g["require_equals"] == {"ui.override": False}
    c1b = g["allowed_unsupported"][0]["check"]
    assert c1b in g["required"] and c1b.startswith("C1b ")


# ── capture-ui: eight names, seven passes, C1b explicitly unsupported on an installed sidecar ────────────────────────────────────────────────────
CAPTURE = "capture-ui"
CAPTURE_SOURCE_C1B = 'C1b the intake is slow to build: a second window is told "loading" (no items, no all-clear, the app\'s sentence, no dismiss), and the reminders appear by themselves with no reload'


def capture_path(ev):
    return ev / slug(MAC) / gate(CAPTURE)["file"]


def test_the_complete_capture_ui_result_with_c1b_unsupported_satisfies_the_gate(tree):
    ev, _ = tree
    g = gate(CAPTURE)
    doc = json.loads(capture_path(ev).read_text())
    by = {r["name"]: r["status"] for r in doc["results"]}
    assert len(g["required"]) == 8 and by[g["allowed_unsupported"][0]["check"]] == "UNSUPPORTED" and sum(v == "PASS" for v in by.values()) == 7
    assert not [f for f in run(ev)["blocking"] if f["gate"] == CAPTURE]


@pytest.mark.parametrize("index", range(8))
def test_a_missing_mandatory_capture_check_fails_the_gate_whichever_of_the_eight_it_is(tree, index):
    ev, _ = tree
    g = gate(CAPTURE)
    gone = g["required"][index]
    edit_json(capture_path(ev), lambda d: d.update(results=[r for r in d["results"] if r["name"] != gone]))
    hits = [f for f in run(ev)["blocking"] if f["gate"] == CAPTURE]
    assert any(f["check"] == gone and f["status"] == "missing" for f in hits), (gone, hits)


def test_an_extra_unnamed_pass_cannot_stand_in_for_a_missing_one(tree):
    ev, _ = tree
    gone = gate(CAPTURE)["required"][2]
    edit_json(capture_path(ev), lambda d: d.update(results=[r for r in d["results"] if r["name"] != gone] + [{"name": "C9 something else that passed", "status": "PASS"},
                                                                                                     {"name": "C2 a lookalike that passed", "status": "PASS"}]))
    hits = [f for f in run(ev)["blocking"] if f["gate"] == CAPTURE]
    assert any(f["check"] == gone and f["status"] == "missing" for f in hits)


def test_a_c1b_pass_reported_by_an_installed_sidecar_is_refused(tree):
    ev, _ = tree
    g = gate(CAPTURE)
    inst = g["allowed_unsupported"][0]["check"]
    edit_json(capture_path(ev), lambda d: [r.update(status="PASS") for r in d["results"] if r["name"] == inst])                     # the installed run says PASS for what cannot be run
    hits = [f for f in run(ev)["blocking"] if f["gate"] == CAPTURE]
    assert any(f["check"] == inst and "must be reported as unsupported" in f["detail"] for f in hits)
    edit_json(capture_path(ev), lambda d: d["results"].append({"name": CAPTURE_SOURCE_C1B, "status": "PASS"}))                     # or reports the source-only check as run
    assert any(f["check"] == CAPTURE_SOURCE_C1B and "cannot run" in f["detail"] for f in run(ev)["blocking"] if f["gate"] == CAPTURE)


def test_a_skipped_test_in_a_mandatory_gate_fails_it_and_a_skip_is_not_counted_as_a_pass(tree):
    ev, _ = tree
    path = ev / slug(MAC) / gate("context-ui")["file"]
    for change in (lambda d: d.update(skipped=3), lambda d: d.update(summary={"passed": 29, "skipped": 1})):
        edit_json(path, change)
        hits = [f for f in run(ev)["blocking"] if f["gate"] == "context-ui" and f["check"] == "skipped"]
        assert hits and hits[0]["status"] == "fail" and "not a pass" in hits[0]["detail"]
        write(path, passing_doc(gate("context-ui"), MAC))
    edit_json(path, lambda d: d["results"].__setitem__(0, dict(d["results"][0], status="SKIPPED")))
    assert [f for f in run(ev)["blocking"] if f["gate"] == "context-ui" and f["status"] in ("skipped", "missing")]       # a skipped row is not one of the passes either


WINDOWS_ONLY = ["windows-x64 (msi)", "windows-x64 (nsis exe)"]


def test_a_run_on_the_windows_variants_only_does_not_need_the_other_variants_evidence(tree):
    """Found on a Windows runner: a gate that names macOS or Linux made the run 'misconfigured' once those variants were left out."""
    ev, manual = tree
    for d in list(ev.iterdir()):
        if not any(slug(v) in d.name for v in WINDOWS_ONLY):
            shutil.rmtree(d)
    only = gr.evaluate(MANIFEST, "ci", ev, None, [], None, None, None, WINDOWS_ONLY)
    assert only["verdict"] == "QUALIFIED", only["blocking"][:6]
    everything = run(ev, manual)                                    # the same evidence, judged on all seven variants: the others are missing
    assert everything["verdict"] != "QUALIFIED" and any(f["variant"] == MAC for f in everything["blocking"])
    broken = ev / slug(WINDOWS_ONLY[0]) / gate("hostile-extraction")["file"]
    broken.unlink()
    again = gr.evaluate(MANIFEST, "ci", ev, None, [], None, None, None, WINDOWS_ONLY)
    assert again["verdict"] != "QUALIFIED" and ("hostile-extraction", WINDOWS_ONLY[0], "fail") in blocking(again) | {(f["gate"], f["variant"], "fail") for f in again["blocking"]}


def manual_gate(gid):
    return next(g for g in MANIFEST["manual_gates"] if g["id"] == gid)


def test_the_acceptance_of_the_signed_installers_must_have_run_on_the_signed_bytes(tree):
    """A QUALIFIED acceptance report is not enough at release scope: it must name the signed installers of both Windows variants as what it ran on (found in review: an unsigned run passed)."""
    ev, manual = tree
    g = manual_gate("windows-signed-acceptance")
    assert run(ev, manual, "release")["verdict"] == "QUALIFIED"
    path = manual / g["dir"] / g["file"]
    for change in (lambda d: d["evidence_record"]["candidate_artifacts"].update({"windows-x64 (msi)": ARTIFACTS["windows-x64 (msi)"]}),       # the unsigned installer
                   lambda d: d["evidence_record"]["candidate_artifacts"].pop("windows-x64 (nsis exe)"),                                          # one variant missing
                   lambda d: d["evidence_record"]["candidate_artifacts"].update({"linux-amd64 (deb)": "c" * 64}),                                  # an extra variant
                   lambda d: d["evidence_record"].update({"candidate_artifacts": {}})):
        original = path.read_text()
        edit_json(path, change)
        report = run(ev, manual, "release")
        assert report["verdict"] != "QUALIFIED" and any(f["gate"] == "windows-signed-acceptance" and f["check"] == "candidate_artifacts" for f in report["blocking"]), change
        path.write_text(original)
    assert run(ev, manual, "release")["verdict"] == "QUALIFIED"


def test_a_retention_report_gate_without_bound_variants_is_misconfigured():
    g = dict(manual_gate("windows-signed-acceptance"))
    g.pop("bound_variants")
    assert any("bound_variants" in p for p in gr.expectation_problems(g))


def test_the_nsis_script_person_gate_is_in_the_release_floor():
    g = manual_gate("windows-nsis-script-person")
    assert g["scope"] == "release" and g["kind"] == "nsis-manual" and g["binds"] == "signed-installer" and "NSIS-MANUAL-VERIFICATION.md" in g["proves"]


# ── the registry assertions of the candidate run (PR #1005): the retention report calls the candidate unqualified when one is missing, skipped or failed ──
WIN_MSI, WIN_NSIS = "windows-x64 (msi)", "windows-x64 (nsis exe)"
REGISTRY_STEPS = ("registry-identity-windows", "registry-previous-windows", "registry-installed-windows", "registry-removed-windows")
REGISTRY_CHECKS = ("registry (after the upgrade to the candidate): the installed product's identity equals tauri.conf.json",
                   "registry (after the upgrade to the candidate): the Uninstall entry's DisplayVersion is the candidate's version",
                   "registry (after the uninstall): the install-location key is gone",
                   "registry (after the uninstall): the vendor key is gone unless it holds something else")


def test_the_registry_steps_are_required_on_the_two_windows_legs_and_only_there():
    steps = {s["id"]: s for s in MANIFEST["candidate_steps"]}
    for sid in REGISTRY_STEPS:
        assert steps[sid]["variants"] == [WIN_MSI, WIN_NSIS], sid
        assert steps[sid]["proves"].strip()
        assert [v for v in MANIFEST["variants"] if gr.applies(steps[sid], v, MANIFEST)] == [WIN_MSI, WIN_NSIS]


@pytest.mark.parametrize("sid", REGISTRY_STEPS)
@pytest.mark.parametrize("variant", [WIN_MSI, WIN_NSIS])
@pytest.mark.parametrize("outcome,status", [("skipped", "skipped"), ("failure", "fail"), (None, "missing")])
def test_a_registry_step_that_did_not_succeed_blocks_the_candidate(tree, sid, variant, outcome, status):
    ev, _ = tree
    edit_json(ev / slug(variant) / "variant.json", lambda d: d["steps"].__setitem__(sid, {"outcome": outcome} if outcome else {}))
    assert ("step " + sid, variant, status) in blocking(run(ev))


def test_the_registry_checks_of_the_upgrade_probe_are_required_on_windows_only():
    g = gate("upgrade-with-approvals", "upgrade_gates")
    entries = [w for w in g["required"] if isinstance(w, dict)]
    assert [(w["check"], w["variants"]) for w in entries] == [(c, ["windows"]) for c in REGISTRY_CHECKS]
    # the list stays within what min_pass lets a gate name
    assert len(g["required"]) <= g["min_pass"] + 4 and not gr.expectation_problems(g)


@pytest.mark.parametrize("check", REGISTRY_CHECKS)
@pytest.mark.parametrize("variant", [WIN_MSI, WIN_NSIS])
def test_an_upgrade_run_without_a_registry_check_is_missing_on_windows(tree, check, variant):
    ev, _ = tree
    g = gate("upgrade-with-approvals", "upgrade_gates")
    source = MANIFEST["upgrade_from"][-1]
    edit_json(ev / slug(f"upgrade {variant} {source}") / g["file"], lambda d: d.update(results=[r for r in d["results"] if r["check"] != check]))
    assert any(f["check"] == check and f["status"] == "missing" and f["variant"] == variant for f in run(ev)["blocking"])


@pytest.mark.parametrize("check", REGISTRY_CHECKS)
def test_a_failed_registry_check_of_the_upgrade_probe_blocks(tree, check):
    ev, _ = tree
    g = gate("upgrade-with-approvals", "upgrade_gates")
    source = MANIFEST["upgrade_from"][0]
    edit_json(ev / slug(f"upgrade {WIN_NSIS} {source}") / g["file"], lambda d: [r.update(status="fail") for r in d["results"] if r["check"] == check])
    assert any(f["check"] == check and f["status"] == "fail" for f in run(ev)["blocking"])


@pytest.mark.parametrize("variant", [MAC, DEB])
def test_the_registry_checks_are_not_asked_of_the_other_variants(tree, variant):
    ev, _ = tree
    g = gate("upgrade-with-approvals", "upgrade_gates")
    source = MANIFEST["upgrade_from"][-1]
    doc = json.loads((ev / slug(f"upgrade {variant} {source}") / g["file"]).read_text())
    assert not [r for r in doc["results"] if r["check"] in REGISTRY_CHECKS]
    assert not any(f["variant"] == variant and f["check"] in REGISTRY_CHECKS for f in run(ev)["blocking"])


def test_every_evidence_folder_the_acceptance_workflow_writes_is_declared_to_the_retention_check():
    """Found in the first 0.1.10 candidate acceptance: four folders of screenshots (failure states, approval records in Chromium and WebKit, capture) were written by the
    workflow and declared nowhere, so the retention check refused every variant as 'evidence that no gate declares an expectation for'."""
    import json
    import re
    root = Path(__file__).resolve().parent.parent
    wf = (root / ".github" / "workflows" / "desktop-candidate-acceptance.yml").read_text(encoding="utf-8")
    manifest = json.loads((root / "packaging" / "acceptance" / "required_gates.json").read_text(encoding="utf-8"))
    declared = {g["file"].split("/")[0] for g in manifest["candidate_gates"] + manifest["upgrade_gates"] if g.get("file")} | set(manifest["evidence_inputs"])
    written = set(re.findall(r"^\s+(\S+-evidence)/\*\.png\s*$", wf, re.M))                    # the folders of screenshots the candidate job uploads
    assert {"failure-states-evidence", "approval-records-evidence", "approval-records-webkit-evidence", "capture-evidence", "pending-ui-evidence"} <= written
    assert written <= declared, sorted(written - declared)


# ── the cap of the product, and the agreement of the two copies of the rules with it ───────────────────────────────────────────────────────────────────────────────────
def two_copies():
    fgspec = importlib.util.spec_from_file_location("functional_gate_for_cap", ACC / "functional_gate.py")
    fgm = importlib.util.module_from_spec(fgspec)
    fgspec.loader.exec_module(fgm)
    return fgm, gr


def test_the_cap_of_lines_is_the_products_in_both_copies():
    from agentic_os.knowledge.answer import MAX_LINES
    fgm, gm = two_copies()
    assert fgm.MAX_LINES == gm.MAX_LINES == MAX_LINES == 6


def eight_lines():
    lines = {f"1.{i}": f"Line {i} of the contract says the figure is {i}00." for i in range(1, 9)}
    user = "LINES\n\n" + "\n\n".join(f"[{k}]\n<<<\n{v}\n>>>" for k, v in lines.items()) + "\n\nQUESTION: q"
    req = json.dumps({"model": "m", "messages": [{"role": "system", "content": "RULES"}, {"role": "user", "content": user}]})

    def resp(content):
        return json.dumps({"model": "m", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    return lines, req, resp


@pytest.mark.parametrize("which", [0, 1])
def test_a_model_naming_more_lines_than_the_product_takes_is_judged_as_the_product_judges_it(which):
    m = two_copies()[which]
    lines, req, resp = eight_lines()
    named = json.dumps({"lines": [f"1.{i}" for i in range(1, 9)]})                      # eight named: the product takes the first six and ignores the rest
    first_six = "\n\n".join(lines[f"1.{i}"] for i in range(1, 7))
    reply = lambda passage: {"text": "t", "model_selected": True, "citations": [{"source": "s", "locator": "a:1", "passage": passage}]}       # noqa: E731
    assert m.derive_case(reply(first_six), [req], [resp(named)])["choice_verified"] is True
    assert m.derive_case(reply(first_six), [req], [resp(named)])["ids_named"] == [f"1.{i}" for i in range(1, 7)]
    all_eight = "\n\n".join(lines[f"1.{i}"] for i in range(1, 9))
    assert m.derive_case(reply(all_eight), [req], [resp(named)])["choice_verified"] is False                     # the app quoted what the product would never take from this choice
    five = "\n\n".join(lines[f"1.{i}"] for i in range(1, 6))
    assert m.derive_case(reply(five), [req], [resp(named)])["choice_verified"] is False                          # and quoting fewer than the first six is not applying the choice
    seventh = "\n\n".join(lines[f"1.{i}"] for i in (1, 2, 3, 4, 5, 7))
    assert m.derive_case(reply(seventh), [req], [resp(named)])["choice_verified"] is False                       # the cap takes the FIRST six, not any six
    dup = json.dumps({"lines": ["1.1", "1.1", "1.2", "1.2", "1.3", "1.4", "1.5", "1.6", "1.7"]})                  # duplicates do not use up the cap
    assert m.derive_case(reply("\n\n".join(lines[f"1.{i}"] for i in range(1, 7))), [req], [resp(dup)])["choice_verified"] is True
    bad_tail = json.dumps({"lines": ["1.1", "1.2", "1.3", "1.4", "1.5", "1.6", "9.9"]})                          # an unoffered identifier beyond the cap still refuses the whole choice
    assert m.derive_case(reply(first_six), [req], [resp(bad_tail)])["choice_verified"] is False
    assert m.derive_case(reply(first_six), [req], [resp(bad_tail)])["ids_named"] is None


def test_the_two_copies_read_identifiers_as_the_product_does():
    from agentic_os.knowledge.answer import MAX_LINES, read_identifiers
    fgm, gm = two_copies()
    allowed = {f"{a}.{b}": object() for a in (1, 2) for b in range(1, 9)}
    raws = ['{"lines": ["1.1", "2.3"]}', '```json\n{"lines": ["1.1", "1.1", "1.2"]}\n```', '{"lines": []}', 'prose {"lines": ["1.1"]} more {"lines": ["2.2", "2.3"]}', '{"lines": ["1.1", "9.9"]}',
            '{"lines": [1]}', '{"other": ["1.1"]}', "no json", "", '{"lines": ["1.1","1.2","1.3","1.4","1.5","1.6","1.7","1.8"]}', '{"lines": "1.1"}', '{"lines": ["2.8", "1.8", "1.7", "1.6", "1.5", "1.4", "1.3"]}']
    for raw in raws:
        product, why = read_identifiers(raw, allowed, MAX_LINES)
        assert fgm.selection_ids(raw, allowed) == product == gm.selection_ids(raw, allowed), raw


# ── the gate report is signed by the owner: it must name, with their sha256, every file a manual gate was judged on ───────────────────────────────────────────────────
def test_the_report_names_every_file_a_manual_gate_was_judged_on_with_its_sha256(tree):
    ev, manual = tree
    r = run(ev, manual, "qualification")
    files = r["evidence_files"]
    for g in MANIFEST["manual_gates"]:
        if g.get("kind") == "nsis-manual" or gr.RANK[g["scope"]] > gr.RANK["qualification"] or not (manual / g["dir"] / g["file"]).is_file():
            continue                                                                      # only the gates judged at this scope are named
        assert f"manual/{g['dir']}/{g['file']}" in files and f"manual/{g['dir']}/tested.json" in files, g["id"]
        if g.get("require_replay"):
            for extra in ("original-functional-gate.json", "calls.jsonl"):
                assert f"manual/{g['dir']}/{extra}" in files, (g["id"], extra)
    for name, digest in files.items():
        if name.startswith("manual/"):
            assert digest == hashlib.sha256((manual / name[len("manual/"):]).read_bytes()).hexdigest(), name


def test_the_reviews_and_their_signature_are_named_in_the_report_when_a_case_was_flagged(tree):
    ev, manual = tree
    folder = flagged_folder(manual)
    files = run(ev, manual, "qualification")["evidence_files"]
    g, _ = pack3_folder(manual)
    for extra in ("reviews.json", "reviews.json.sig", "functional-gate.json", "original-functional-gate.json", "calls.jsonl", "tested.json"):
        assert f"manual/{g['dir']}/{extra}" in files, extra
    assert files[f"manual/{g['dir']}/reviews.json"] == hashlib.sha256((folder / "reviews.json").read_bytes()).hexdigest()
    (folder / "calls.jsonl").write_text((folder / "calls.jsonl").read_text() + "\n")                      # one byte more after the report was made: the hashes of the report are not those of the folder
    assert run(ev, manual, "qualification")["evidence_files"][f"manual/{g['dir']}/calls.jsonl"] != files[f"manual/{g['dir']}/calls.jsonl"]


# ── the damaged-approval-store gate names every row its script can produce ───────────────────────────────────────────────────────────────────────────────────────────
def test_the_damaged_store_gate_requires_every_row_its_script_produces_and_the_older_list_is_one_of_them():
    """The rows come from the script's own case list, so that a case added there without a required row (or a required row of a case the script no
    longer has) is a failure here. The older-copy case is the one added for black-box finding B06: four rows, and one for putting the file back."""
    spec = importlib.util.spec_from_file_location("damaged_store_gate_script", ACC / "damaged_store.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    g = gate("damaged-approval-store")
    expected = ["control: an untouched copy of the profile starts and shows the same request waiting"]
    for name, _relative, _damage, undo in script.CASES:
        expected += [f"{name}: {prop}" for prop in script.PROPERTIES]
        if undo:
            expected.append(f"{name}: the same request waits again once the cause is undone")
    assert sorted(g["required"]) == sorted(expected) and len(set(g["required"])) == len(g["required"])
    assert g["min_pass"] == len(expected) == 66, "min_pass is the number of rows a run on a system where every case can be made produces"
    older = "requests.sqlite is an older copy that lacks the waiting request"
    assert [n for n, *_ in script.CASES].count(older) == 1 and sum(r.startswith(older + ":") for r in g["required"]) == 5
    assert script.older_copy in [d for _, _, d, _ in script.CASES]
    # a DELETED ledger, with its checkpoint kept and with it deleted too (a cut ledger is another case): five rows each, the last one for putting it back
    for name, damage in (("the ledger is missing and its checkpoint is kept", script.ledger_missing),
                         ("the ledger and its checkpoint are both missing", script.ledger_and_checkpoint_missing)):
        assert [(n, r, d, u) for n, r, d, u in script.CASES if n == name] == [(name, "writes/events.jsonl", damage, True)]
        assert sum(r.startswith(name + ":") for r in g["required"]) == 5 and damage in script.UNDONE


# ── the damaged-record browser run names its deleted-ledger checks in both browsers ────────────────────────────────────────────────────────────────────────────────────
def test_the_approval_records_gates_require_the_deleted_ledger_checks_as_the_script_names_them():
    """R8 (the ledger deleted, its checkpoint kept) and R9 (both deleted) are required in Chromium and in WebKit, by the names the script gives them, and min_pass
    counts them: a run that lacks either, or reports it skipped, is not qualified."""
    source = (ACC / "approval_records_ui.mjs").read_text(encoding="utf-8")
    names = [m.replace("\\'", "'") for m in re.findall(r"await check\('((?:[^'\\]|\\.)*)'", source)]
    assert [n[:3] for n in names if re.match(r"R\d ", n)] == ["R0 ", "R1 ", "R2 ", "R3 ", "R4 ", "R5 ", "R6 ", "R8 ", "R9 ", "R7 "]
    for gid in ("approval-records", "approval-records-webkit"):
        g = gate(gid)
        assert sorted(g["required"]) == sorted(names) and g["min_pass"] == len(names) == 11, gid
    r8 = next(n for n in names if n.startswith("R8 "))
    assert "deleted" in r8 and "checkpoint kept" in r8 and "no ledger is made again" in r8
    assert "both deleted" in next(n for n in names if n.startswith("R9 "))


@pytest.mark.parametrize("gid", ["approval-records", "approval-records-webkit"])
@pytest.mark.parametrize("which", ["R8 ", "R9 "])
@pytest.mark.parametrize("how", ["dropped", "skipped", "failed"])
def test_a_deleted_ledger_check_that_did_not_pass_blocks_the_candidate(tree, gid, which, how):
    ev, _ = tree
    g = gate(gid)
    want = next(c for c in g["required"] if c.startswith(which))

    def change(d):
        if how == "dropped":
            d["results"] = [r for r in d["results"] if r["name"] != want] + [{"name": "an easier check", "status": "PASS"}]
        else:
            next(r for r in d["results"] if r["name"] == want)["status"] = "SKIPPED" if how == "skipped" else "FAIL"
    edit_json(ev / slug(MAC) / g["file"], change)
    r = run(ev)
    assert r["verdict"] == "NOT QUALIFIED" and any(f["gate"] == gid and f["variant"] == MAC for f in r["blocking"]), r["blocking"][:5]


@pytest.mark.parametrize("case", ["the ledger is missing and its checkpoint is kept", "the ledger and its checkpoint are both missing"])
def test_a_deleted_ledger_row_that_did_not_pass_blocks_every_variant(tree, case):
    ev, _ = tree
    g = gate("damaged-approval-store")
    want = f"{case}: ends by itself with the launcher's error record and starts nothing"
    for variant in MANIFEST["variants"]:
        path = ev / slug(variant) / g["file"]
        assert path.exists(), f"the damaged-store gate is not required on {variant}"
        edit_json(path, lambda d: next(x for x in d["results"] if x["check"] == want).__setitem__("status", "fail"))
        assert ("damaged-approval-store", variant, "fail") in blocking(run(ev)), variant
        edit_json(path, lambda d: next(x for x in d["results"] if x["check"] == want).__setitem__("status", "pass"))


def test_the_snap_journey_is_bound_to_the_candidate_snap_it_names(tree):
    """Delta review D7: the snap is not a candidate variant, so its integrated-journey gate had no binding: a run on any snap qualified.
    At presign and release it must have run on the .snap given with --journey-artifacts."""
    ev, manual = tree
    g = gate("integrated-journey-linux-snap", "manual_gates")
    assert g["binds"] == "journey-installer" and g["variant"] not in MANIFEST["variants"]
    snap = (g["id"], g["variant"], "fail")
    for scope in ("presign", "release"):
        assert snap not in blocking(run(ev, manual, scope))
        assert snap in blocking(run(ev, manual, scope, journey_artifacts={})), scope                         # no candidate snap named
        assert snap in blocking(run(ev, manual, scope, journey_artifacts={g["variant"]: "1" * 64})), scope   # another snap
    assert snap not in blocking(run(ev, manual, "qualification", journey_artifacts={}))


# ── the app's own connection test when the model is saved (agentic_os/model_egress.probe_chat): one call owned by no case, accounted for exactly ─────────────────────
SETUP_BODY = json.dumps({"messages": [{"role": "user", "content": "Reply with the single word: ready"}], "max_tokens": 16, "temperature": 0, "stream": False, "model": "alias"})


def with_setup_call(manual, body=SETUP_BODY, ids=("r-setup",), position=0):
    """Rewrite the realmodel-pack3 evidence as a run whose first call (or the call at ``position``) is the app's connection test, named in ``model_setup_call_ids``."""
    g = gate("realmodel-pack3", "manual_gates")
    doc, calls, replies = realmodel_parts(g, passing_doc(g, g["variant"]))
    resp = json.dumps({"id": "chat-s", "model": "alias", "choices": [{"index": 0, "finish_reason": "length", "message": {"role": "assistant", "content": None, "reasoning": "We need to reply"}}],
                       "usage": {"prompt_tokens": 10, "completion_tokens": 16}})
    calls.insert(position, {"request_id": "r-setup", "t_request": 0.5, "t_response": 0.9, "alias_asked": "alias", "response_model": "alias", "status": 200, "nonempty": False,
                            "finish": "length", "completion_tokens": 16, "request_body": body, "response_body": resp})
    n, cases = len(calls), len(doc["detail"]["model"])
    doc["summary"].update(model_calls_record=[{k: v for k, v in c.items() if k not in ("request_body", "response_body")} for c in calls], model_calls=n, model_answered=n,
                          finish={"stop": n - 1, "length": 1}, model_setup_call_ids=list(ids))
    folder = manual / g["dir"]
    write_replay_folder(folder, g, doc, calls, replies)
    rp = json.loads((folder / "functional-gate.json").read_text())
    rp["summary"]["replay"].update(cases_saved=cases, reproduced_cases=cases)
    (folder / "functional-gate.json").write_text(json.dumps(rp))


def test_the_apps_connection_test_at_model_setup_is_accounted_for(tree):
    ev, manual = tree
    with_setup_call(manual)
    assert findings_of(ev, manual) == []


@pytest.mark.parametrize("name,kwargs,key", [
    ("the setup call is not named: a call no case owns", {"ids": ()}, "summary.model_calls_record"),
    ("two setup calls", {"ids": ("r-setup", "r-0001")}, "summary.model_setup_call_ids"),
    ("the setup call is not the run's first", {"position": 1}, "summary.model_setup_call_ids"),
    ("a case's call named as the setup", {"ids": ("r-0001",)}, "summary.model_setup_call_ids"),
    ("the setup call's request carries more than the test (a case's rules)",
     {"body": json.dumps({"model": "alias", "messages": [{"role": "system", "content": "RULES"}, {"role": "user", "content": "Reply with the single word: ready"}], "max_tokens": 16})},
     "summary.model_setup_call_ids"),
    ("the setup call asks for more than 16 tokens", {"body": SETUP_BODY.replace('"max_tokens": 16', '"max_tokens": 900')}, "summary.model_setup_call_ids"),
    ("the setup call asks another model", {"body": SETUP_BODY.replace('"model": "alias"', '"model": "other"')}, "summary.model_setup_call_ids"),
    ("the setup call asks another question", {"body": SETUP_BODY.replace("ready", "the warranty period")}, "summary.model_setup_call_ids"),
])
def test_a_setup_call_is_accepted_only_as_the_apps_exact_connection_test(tree, name, kwargs, key):
    ev, manual = tree
    with_setup_call(manual, **kwargs)
    assert any(f["check"] == key for f in findings_of(ev, manual)), (name, findings_of(ev, manual))


def test_the_gate_knows_the_connection_test_the_app_really_sends():
    """The body the gate accepts is the one agentic_os/model_egress.probe_chat sends: captured from a real request to a local server."""
    import http.server
    import threading
    sys.path.insert(0, str(REPO))
    from agentic_os.model_egress import probe_chat
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
            raw = json.dumps({"model": "alias", "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ready"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        probe_chat(f"http://127.0.0.1:{srv.server_address[1]}", "alias", "", timeout=10)
    finally:
        srv.shutdown()
    assert len(seen) == 1 and gr.is_setup_probe(seen[0], "alias"), seen
    assert not gr.is_setup_probe(seen[0], "another-alias")
