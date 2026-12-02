"""The gate windows-nsis-script-person (packaging/signing/NSIS-MANUAL-VERIFICATION.md): a record of the manual verification of the NSIS setup is accepted only if it is complete, bound to the
signed setup, the frozen unsigned setup and the candidate commit, backed by capture files, and attested by a listed person's signature. Every way of failing is a test."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging" / "signing"))
import nsis_manual_fixture as nsf  # noqa: E402
import test_gate_retention as T  # noqa: E402

gr = T.gr
GATE = "windows-nsis-script-person"
SIGNED_NSIS = T.SIGNED["windows-x64 (nsis exe)"]
UNSIGNED_NSIS = T.ARTIFACTS["windows-x64 (nsis exe)"]


@pytest.fixture()
def world(tmp_path):
    ev, manual = T.make_evidence(tmp_path)
    return ev, manual, manual / "windows-nsis-script-person"


def judge(world, commit=nsf.COMMIT, post_sign=None):
    ev, manual, _ = world
    report = gr.evaluate(T.MANIFEST, "release", ev, manual, [], T.ARTIFACTS, T.SIGNED, commit, None, post_sign)
    return [f for f in report["blocking"] if f["gate"] == GATE]


def refit(world, mutate, **kw):
    """Rewrite the record with a mutation and sign it again with the valid key: the signature is good, so the refusal is for the mutation itself."""
    _, _, folder = world
    nsf.write_manual(folder, T.NSIS_KEYS, kw.pop("signed", SIGNED_NSIS), kw.pop("unsigned", UNSIGNED_NSIS), mutate=mutate, **kw)


def check_of(findings):
    return " | ".join(f["check"] + " " + f["detail"] for f in findings)


def test_a_complete_attested_record_of_the_signed_setup_satisfies_the_gate(world):
    assert judge(world) == []
    assert judge(world, post_sign=None) == []


def test_the_gate_is_of_the_nsis_variant_bound_to_the_signed_installer_and_is_in_the_release_scope():
    g = next(g for g in T.MANIFEST["manual_gates"] if g["id"] == GATE)
    assert g["scope"] == "release" and g["variant"] == "windows-x64 (nsis exe)" and g["binds"] == "signed-installer" and g["kind"] == "nsis-manual"
    real = json.loads((T.ACC / "required_gates.json").read_text())
    assert next(x for x in real["manual_gates"] if x["id"] == GATE)["allowed_signers"] == "packaging/signing/nsis-verifiers.allowed-signers"


def test_the_repository_lists_no_verifier_yet_so_no_record_can_pass_until_the_owner_adds_one():
    lines = [l for l in (T.REPO / "packaging" / "signing" / "nsis-verifiers.allowed-signers").read_text().splitlines() if l.strip() and not l.startswith("#")]
    assert lines == []
    doc = json.loads(json.dumps(nsf.record(SIGNED_NSIS, UNSIGNED_NSIS)))
    rows = dict(gr.nsis_manual_rows(doc, {"_path": "/nonexistent/person.json", "_signed": T.SIGNED, "_artifacts": T.ARTIFACTS, "_candidate_commit": nsf.COMMIT, "allowed_signers": "packaging/signing/nsis-verifiers.allowed-signers"}))
    assert any(v == "fail" for k, v in rows.items() if "attested" in k)


# ── the record is missing, unattested, or attested by the wrong person ────────────────────────────────────────────────────────────────────

def test_a_missing_record_is_missing(world):
    shutil.rmtree(world[2])
    f = judge(world)
    assert f and f[0]["status"] == "missing"


def test_an_unsigned_record_is_refused(world):
    refit(world, None, sign=False)
    assert "has no signature" in check_of(judge(world))


def test_a_record_altered_after_it_was_signed_is_refused(world):
    path = world[2] / "person.json"
    rec = json.loads(path.read_text())
    rec["performer"]["name"] = "Someone Else"
    path.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")
    assert "does not verify" in check_of(judge(world))


def test_a_record_signed_by_a_key_nobody_listed_is_refused(world, tmp_path):
    other = nsf.make_keys(tmp_path / "other")
    path = world[2] / "person.json"
    (world[2] / "person.json.sig").unlink()
    subprocess.run(["ssh-keygen", "-Y", "sign", "-n", nsf.NAMESPACE, "-f", str(other["key"]), str(path)], check=True, capture_output=True)
    assert "does not verify" in check_of(judge(world))


def test_a_signature_in_another_namespace_is_refused(world):
    path = world[2] / "person.json"
    (world[2] / "person.json.sig").unlink()
    subprocess.run(["ssh-keygen", "-Y", "sign", "-n", "file", "-f", str(T.NSIS_KEYS["key"]), str(path)], check=True, capture_output=True)
    assert "does not verify" in check_of(judge(world))


def test_a_principal_that_is_not_listed_is_refused(world):
    def other(rec, cap):
        rec["performer"]["principal"] = "stranger@example.invalid"
    refit(world, other)
    assert "does not verify" in check_of(judge(world))


def test_a_record_signed_with_the_release_key_is_refused(world, monkeypatch):
    fp = subprocess.run(["ssh-keygen", "-lf", str(T.NSIS_KEYS["key"]) + ".pub"], capture_output=True, text=True).stdout.split()[1]
    monkeypatch.setattr(gr, "RELEASE_KEY_FINGERPRINT", fp)
    assert "release key" in check_of(judge(world))


def test_an_empty_list_of_verifier_keys_refuses_every_record(world, monkeypatch, tmp_path):
    empty = tmp_path / "empty.allowed"
    empty.write_text("# nobody\n")
    monkeypatch.setitem(next(g for g in T.MANIFEST["manual_gates"] if g["id"] == GATE), "allowed_signers", str(empty))
    assert "no verifier key is listed" in check_of(judge(world))


def test_a_list_of_verifier_keys_that_is_not_there_refuses_the_record(world, monkeypatch, tmp_path):
    monkeypatch.setitem(next(g for g in T.MANIFEST["manual_gates"] if g["id"] == GATE), "allowed_signers", str(tmp_path / "nope"))
    assert "is not there" in check_of(judge(world))


# ── the record names other bytes, another commit, another record ──────────────────────────────────────────────────────────────────────────

def test_a_record_of_another_signed_setup_is_refused(world):
    refit(world, None, signed="1" * 64)
    assert "SIGNED NSIS setup" in check_of(judge(world))


def test_a_record_that_names_the_unsigned_setup_as_the_signed_one_is_refused(world):
    refit(world, None, signed=UNSIGNED_NSIS)
    assert "SIGNED NSIS setup" in check_of(judge(world))


def test_a_record_compared_with_another_unsigned_setup_is_refused(world):
    refit(world, None, unsigned="2" * 64)
    assert "UNSIGNED NSIS setup" in check_of(judge(world))


def test_a_record_of_another_commit_is_refused(world):
    refit(world, None, commit="e" * 40)
    assert "candidate commit" in check_of(judge(world))


def test_a_run_that_names_no_candidate_commit_cannot_accept_the_record(world):
    assert "candidate commit" in check_of(judge(world, commit=None))


def test_a_record_that_names_another_post_sign_record_is_refused_when_the_record_is_given(world):
    refit(world, None, post_sign="b" * 64)
    assert "post-sign record" in check_of(judge(world, post_sign="a" * 64))
    refit(world, None, post_sign="a" * 64)
    assert judge(world, post_sign="a" * 64) == []


def test_a_record_with_no_post_sign_record_hash_is_refused(world):
    refit(world, lambda rec, cap: rec.pop("post_sign_record_sha256"))
    assert "post-sign record" in check_of(judge(world))


def test_the_binding_of_tested_json_to_the_signed_setup_still_holds(world):
    (world[2] / "tested.json").write_text(json.dumps({"artifact": "x", "sha256": "0" * 64, "installer_sha256": UNSIGNED_NSIS}))
    assert "installer_sha256" in check_of(judge(world))


# ── the record is incomplete or says fail ─────────────────────────────────────────────────────────────────────────────────────────────────

def edit(fn):
    return lambda rec, cap: fn(rec)


@pytest.mark.parametrize("name,mutate,text", [
    ("another schema", edit(lambda r: r.update(schema="redevops.nsis-manual-verification/2")), "schema"),
    ("a failed result", edit(lambda r: r.update(result="fail")), "recorded a pass"),
    ("a missing date", edit(lambda r: r.pop("date")), "is dated"),
    ("a date that is not a date", edit(lambda r: r.update(date="yesterday")), "is dated"),
    ("a step missing", edit(lambda r: r["steps"].pop("S5")), "every step"),
    ("a step that failed", edit(lambda r: r["steps"]["S3"].update(result="fail")), "every step"),
    ("a step with no finish time", edit(lambda r: r["steps"]["S2"].pop("finished")), "every step"),
    ("an extra step", edit(lambda r: r["steps"].update(S99={"result": "pass", "finished": "x"})), "every step"),
    ("a criterion missing", edit(lambda r: r["criteria"].pop("C7")), "every criterion"),
    ("a criterion that failed", edit(lambda r: r["criteria"]["C3"].update(result="fail")), "every criterion"),
    ("a criterion with no detail", edit(lambda r: r["criteria"]["C4"].update(detail="  ")), "every criterion"),
    ("a criterion with no evidence", edit(lambda r: r["criteria"]["C5"].update(evidence=[])), "every criterion"),
    ("a criterion whose evidence is no capture of the record", edit(lambda r: r["criteria"]["C6"].update(evidence=["somewhere_else"])), "every criterion"),
    ("an extra criterion", edit(lambda r: r["criteria"].update(C99={"result": "pass", "detail": "x", "evidence": ["system_diff_signed"]})), "every criterion"),
    ("a difference from the unsigned setup", edit(lambda r: r.update(differences_from_unsigned=["a new Run key"])), "behaves exactly"),
    ("differences that are not a list", edit(lambda r: r.pop("differences_from_unsigned")), "behaves exactly"),
    ("a performer who authored the build", edit(lambda r: r["performer"].update(not_build_author=False)), "performer is a named person"),
    ("a performer who signs releases", edit(lambda r: r["performer"].update(not_signer=False)), "performer is a named person"),
    ("a performer with no independence statement", edit(lambda r: r["performer"].update(independence_statement="")), "performer is a named person"),
    ("a performer with no organisation", edit(lambda r: r["performer"].pop("organisation")), "performer is a named person"),
    ("a performer that is not a person", edit(lambda r: r["performer"].update(person=False)), "performer is a named person"),
    ("a machine that was not reverted", edit(lambda r: r["performer"]["machine"].update(snapshot_reverted=False)), "clean snapshot"),
    ("a machine that is not virtual", edit(lambda r: r["performer"]["machine"].update(virtual=False)), "clean snapshot"),
    ("a machine with no OS build", edit(lambda r: r["performer"]["machine"].update(os_build="")), "clean snapshot"),
])
def test_an_incomplete_or_failed_record_is_refused_even_when_it_is_properly_signed(world, name, mutate, text):
    refit(world, mutate)
    assert text in check_of(judge(world)), (name, check_of(judge(world)))


# ── the capture files ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_capture_file_that_was_changed_after_the_record_named_its_hash_is_refused(world):
    (world[2] / "captures" / "system_diff_signed.txt").write_bytes(b"another content")
    assert "capture" in check_of(judge(world))


@pytest.mark.parametrize("name,mutate", [
    ("a capture file missing", lambda rec, cap: (cap / "system_diff_unsigned.txt").unlink()),
    ("an empty capture file", lambda rec, cap: ((cap / "baseline_unsigned_capture.txt").write_bytes(b""), rec["captures"]["baseline_unsigned_capture"].update(sha256=hashlib.sha256(b"").hexdigest()))),
    ("a capture the record does not name", lambda rec, cap: rec["captures"].pop("system_diff_uninstall")),
    ("a capture with no hash", lambda rec, cap: rec["captures"]["observed_signed_capture"].update(sha256="")),
    ("a capture outside the captures folder", lambda rec, cap: rec["captures"]["system_diff_signed"].update(file="../person.json")),
    ("a capture with a path", lambda rec, cap: rec["captures"]["system_diff_signed"].update(file="sub/x.txt")),
    ("a capture with a backslash path", lambda rec, cap: rec["captures"]["system_diff_signed"].update(file="..\\x.txt")),
    ("captures that are not an object", lambda rec, cap: rec.update(captures=[])),
])
def test_a_missing_empty_unnamed_or_misplaced_capture_is_refused(world, name, mutate):
    refit(world, mutate)
    assert "capture" in check_of(judge(world)), (name, check_of(judge(world)))


def test_a_record_that_is_not_json_is_refused(world):
    (world[2] / "person.json").write_text("not json")
    assert judge(world)


def test_the_helper_that_seals_a_record_and_the_gate_agree(tmp_path):
    import nsis_manual_record as helper
    folder = tmp_path / "manual"
    nsf.write_manual(folder, T.NSIS_KEYS, SIGNED_NSIS, UNSIGNED_NSIS)
    rec = json.loads((folder / "person.json").read_text())
    for k, v in rec["captures"].items():
        v["sha256"] = "0" * 64
    (folder / "person.json").write_text(json.dumps(rec))
    helper.seal(folder / "person.json")                                    # recomputes every capture's hash from the files
    sealed = json.loads((folder / "person.json").read_text())
    assert all(v["sha256"] == hashlib.sha256((folder / "captures" / v["file"]).read_bytes()).hexdigest() for v in sealed["captures"].values())
    extra = {"allowed_signers": str(T.NSIS_KEYS["allowed"]), "_signed": T.SIGNED, "_artifacts": T.ARTIFACTS, "_candidate_commit": nsf.COMMIT}
    assert helper.problems(folder / "person.json", extra) == []                       # sealing recomputed the hashes the fixture had written: the same bytes, so the signature still holds
    (folder / "captures" / "system_diff_signed.txt").write_bytes(b"changed")
    assert any("capture" in p for p in helper.problems(folder / "person.json", extra))
    assert helper.main(["check", "--record", str(folder / "person.json"), "--signed-sha256", SIGNED_NSIS, "--unsigned-sha256", UNSIGNED_NSIS, "--commit", nsf.COMMIT,
                        "--allowed-signers", str(T.NSIS_KEYS["allowed"])]) == 1
    helper.template(__import__("argparse").Namespace(out=str(tmp_path / "t"), commit=nsf.COMMIT, tree="d" * 40, signed_sha256=SIGNED_NSIS, unsigned_sha256=UNSIGNED_NSIS,
                                                    post_sign_record=str(folder / "person.json"), installer_name="x-setup.exe"))
    tpl = json.loads((tmp_path / "t" / "person.json").read_text())
    assert set(tpl["steps"]) == set(nsf.STEPS) and set(tpl["criteria"]) == set(nsf.CRITERIA) and tpl["result"] == "pending"
    assert helper.problems(tmp_path / "t" / "person.json", extra)                           # an unfilled template is never accepted


# ── the document, the gate and the docs that point to it agree ────────────────────────────────────────────────────────────────────────────

DOC = (T.REPO / "packaging" / "signing" / "NSIS-MANUAL-VERIFICATION.md").read_text()


def test_the_manual_verification_document_names_exactly_the_steps_criteria_captures_and_namespace_the_gate_checks():
    import re
    assert re.findall(r"^\* \*\*(S\d+) - ", DOC, re.M) == list(gr.NSIS_STEPS)
    assert re.findall(r"^\* \*\*(C\d+) - ", DOC, re.M) == list(gr.NSIS_CRITERIA)
    for k in gr.NSIS_CAPTURES:
        assert k in DOC, k
    for needle in (gr.NSIS_NAMESPACE, gr.NSIS_SCHEMA, gr.RELEASE_KEY_FINGERPRINT, "nsis-verifiers.allowed-signers", "person.json.sig", "post-sign record", "never be excepted", "differences_from_unsigned",
                   "not the author of the build".replace("not the author of the build", "Not an author of the build"), "nsis_manual_record.py"):
        assert needle in DOC, needle
    assert "windows-x64 (nsis exe)" in DOC and "signed_links" in DOC


def test_the_procedure_and_the_review_brief_point_to_the_document_and_the_gate_has_no_person_kind_any_more():
    for name in ("SIGNING-PROCEDURE-R0PRIME.md", "WINDOWS-SIGNING-REVIEW-BRIEF.md"):
        assert "NSIS-MANUAL-VERIFICATION.md" in (T.REPO / "packaging" / "signing" / name).read_text(), name
    g = next(g for g in json.loads((T.ACC / "required_gates.json").read_text())["manual_gates"] if g["id"] == GATE)
    assert g["kind"] == "nsis-manual" and "NSIS-MANUAL-VERIFICATION.md" in g["proves"]


def test_an_nsis_manual_gate_that_does_not_name_its_verifier_keys_or_is_not_bound_is_misconfigured():
    g = dict(next(g for g in T.MANIFEST["manual_gates"] if g["id"] == GATE))
    assert gr.expectation_problems(g) == []
    for change in ({"allowed_signers": ""}, {"binds": ""}, {"variant": "windows-x64 (msi)"}):
        assert any("nsis-manual" in p for p in gr.expectation_problems({**g, **change})), change
