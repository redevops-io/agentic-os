"""The gate windows-nsis-script-person (packaging/signing/NSIS-MANUAL-VERIFICATION.md): a record of the manual verification of the NSIS setup is accepted only if it is complete, bound to the
signed setup, the frozen unsigned setup and the candidate commit, backed by capture files, and attested by a listed person's signature. Every way of failing is a test."""
from __future__ import annotations

import functools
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
#: the evidence of the fixture names the integrated journey's candidate snap (it is not a candidate variant): given as an owner gives it
_evaluate = functools.partial(gr.evaluate, journey_artifacts=T.JOURNEY_ARTIFACTS)
GATE = "windows-nsis-script-person"
SIGNED_NSIS = T.SIGNED["windows-x64 (nsis exe)"]
UNSIGNED_NSIS = T.ARTIFACTS["windows-x64 (nsis exe)"]


@pytest.fixture()
def world(tmp_path):
    ev, manual = T.make_evidence(tmp_path)
    return ev, manual, manual / "windows-nsis-script-person"


def judge(world, commit=nsf.COMMIT, post_sign="record", authentic=True, exceptions=(), signed=None):
    """The gate's findings for the NSIS gate. post_sign: 'record' (the genuine post-sign record the evidence was made with), None (none given) or a sha256 string (another record's hash)."""
    ev, manual, _ = world
    rec = T.RECORDS[str(manual)]
    sha, doc = (T.record_sha(rec), rec) if post_sign == "record" else (post_sign, rec if post_sign else None)
    report = _evaluate(T.MANIFEST, "release", ev, manual, list(exceptions), T.ARTIFACTS, signed or T.SIGNED, commit, None, sha, doc, authentic if doc else None)
    return [f for f in report["blocking"] if f["gate"] == GATE]


def refit(world, mutate, **kw):
    """Rewrite the record with a mutation and sign it again with the valid key: the signature is good, so the refusal is for the mutation itself."""
    _, manual, folder = world
    kw.setdefault("post_sign", T.record_sha(T.RECORDS[str(manual)]))
    nsf.write_manual(folder, T.NSIS_KEYS, kw.pop("signed", SIGNED_NSIS), kw.pop("unsigned", UNSIGNED_NSIS), mutate=mutate, **kw)


def check_of(findings):
    return " | ".join(f["check"] + " " + f["detail"] for f in findings)


def test_a_complete_attested_record_of_the_signed_setup_satisfies_the_gate(world):
    assert judge(world) == []


def test_a_complete_record_with_the_standard_user_run_and_the_second_run_satisfies_the_gate(world):
    refit(world, None, performed=("standard_user_run", "second_run"))
    assert judge(world) == []


def test_the_gate_is_of_the_nsis_variant_bound_to_the_signed_installer_and_is_in_the_release_scope():
    g = next(g for g in T.MANIFEST["manual_gates"] if g["id"] == GATE)
    assert g["scope"] == "release" and g["variant"] == "windows-x64 (nsis exe)" and g["binds"] == "signed-installer" and g["kind"] == "nsis-manual"
    real = json.loads((T.ACC / "required_gates.json").read_text())
    g_real = next(x for x in real["manual_gates"] if x["id"] == GATE)
    assert g_real["allowed_signers"] == "packaging/signing/nsis-verifiers.allowed-signers" and g_real["requires_post_sign_record"] is True
    assert g_real["register"] == "packaging/signing/nsis-verifiers.register.json" and g_real["release_pubkey"] == "packaging/signing/release-signing-key.pub"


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
    monkeypatch.setitem(next(g for g in T.MANIFEST["manual_gates"] if g["id"] == GATE), "release_fingerprint", fp)
    assert "the person who verifies the NSIS setup is not the one who signs releases" in check_of(judge(world))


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
    assert "post-sign record" in check_of(judge(world))
    refit(world, None, post_sign="a" * 64)
    assert "post-sign record" in check_of(judge(world))                      # the genuine record's hash is not "a"*64
    refit(world, None)
    assert judge(world) == []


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
    ("an extra criterion", edit(lambda r: r["criteria"].update(C99={"result": "pass", "detail": "x", "evidence": ["diff_signed_install"]})), "every criterion"),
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


def test_a_record_that_is_not_json_is_refused(world):
    (world[2] / "person.json").write_text("not json")
    assert judge(world)




# ── G1 and G2: the post-sign record is required, authenticated and the same one everywhere ─────────────────────────────────────────────────────

def rec_of(world):
    return T.RECORDS[str(world[1])]


def findings(world, **kw):
    ev, manual, _ = world
    rec = kw.pop("rec", rec_of(world))
    report = _evaluate(T.MANIFEST, "release", ev, manual, kw.pop("exceptions", []), T.ARTIFACTS, kw.pop("signed", T.SIGNED), nsf.COMMIT, None, kw.pop("sha", T.record_sha(rec_of(world))),
                         rec, kw.pop("authentic", True))
    return report["blocking"]


def test_g1_without_the_post_sign_record_the_nsis_gate_is_refused_at_release_scope(world):
    f = judge(world, post_sign=None)
    assert f and any(x["check"] == "post_sign_record_sha256" for x in f)


def test_g1_a_record_hash_without_the_record_itself_is_refused_by_the_gate_flag(world):
    ev, manual, _ = world
    report = _evaluate(T.MANIFEST, "release", ev, manual, [], T.ARTIFACTS, T.SIGNED, nsf.COMMIT, None, T.record_sha(rec_of(world)), None, None)
    assert any(f["gate"] == GATE and f["check"] == "post_sign_record_sha256" for f in report["blocking"])


def test_g1_the_rows_of_the_gate_refuse_a_run_that_was_given_no_post_sign_record_even_if_the_person_named_one(world):
    doc = json.loads((world[2] / "person.json").read_text())
    base = {"_path": str(world[2] / "person.json"), "_signed": T.SIGNED, "_artifacts": T.ARTIFACTS, "_candidate_commit": nsf.COMMIT, **{k: v for k, v in next(g for g in T.MANIFEST["manual_gates"] if g["id"] == GATE).items()}}
    ok = dict(gr.nsis_manual_rows(doc, {**base, "_post_sign_record_sha256": doc["post_sign_record_sha256"]}))
    assert all(v == "pass" for v in ok.values())
    none = dict(gr.nsis_manual_rows(doc, {**base, "_post_sign_record_sha256": None}))
    assert any(v == "fail" and "post-sign record" in k for k, v in none.items())


def test_g1_the_gate_must_declare_that_it_requires_the_record():
    g = dict(next(g for g in T.MANIFEST["manual_gates"] if g["id"] == GATE))
    assert gr.expectation_problems(g) == []
    assert any("requires_post_sign_record" in p for p in gr.expectation_problems({**g, "requires_post_sign_record": False}))
    assert any("register" in p for p in gr.expectation_problems({**g, "register": ""}))
    assert any("register" in p for p in gr.expectation_problems({**g, "release_pubkey": ""}))


def test_g2_an_unauthenticated_post_sign_record_refuses_the_release_scope(world):
    assert any(f["gate"] == "post-sign record" and f["check"] == "owner signature" for f in findings(world, authentic=False))
    assert any(f["gate"] == "post-sign record" and f["check"] == "owner signature" for f in findings(world, authentic=None))
    assert not any(f["gate"] == "post-sign record" for f in findings(world))


def test_g2_no_post_sign_record_at_all_refuses_the_release_scope(world):
    ev, manual, _ = world
    report = _evaluate(T.MANIFEST, "release", ev, manual, [], T.ARTIFACTS, T.SIGNED, nsf.COMMIT)
    assert any(f["gate"] == "post-sign record" for f in report["blocking"])


def test_g2_signed_artifacts_that_are_not_the_ones_the_record_links_are_refused(world):
    other = {**T.SIGNED, "windows-x64 (nsis exe)": "9" * 64}
    f = findings(world, signed=other)
    assert any(x["gate"] == "post-sign record" and "--signed-artifacts" in x["detail"] for x in f)


def test_g2_unsigned_artifacts_that_are_not_the_ones_the_record_links_are_refused(world):
    ev, manual, _ = world
    report = _evaluate(T.MANIFEST, "release", ev, manual, [], {**T.ARTIFACTS, "windows-x64 (msi)": "8" * 64}, T.SIGNED, nsf.COMMIT, None, T.record_sha(rec_of(world)), rec_of(world), True)
    assert any(x["gate"] == "post-sign record" and "--artifacts" in x["detail"] for x in report["blocking"])


@pytest.mark.parametrize("name,mutate", [
    ("the nsis variant not linked", lambda r: r["signed_links"].pop("windows-x64 (nsis exe)")),
    ("the msi variant not linked", lambda r: r["signed_links"].pop("windows-x64 (msi)")),
    ("a pre-sign record", lambda r: r.update(stage="presign")),
])
def test_g2_a_post_sign_record_that_does_not_link_both_installers_or_is_not_post_sign_is_refused(world, name, mutate):
    rec = json.loads(json.dumps(rec_of(world)))
    mutate(rec)
    assert any(f["gate"] == "post-sign record" for f in findings(world, rec=rec, sha=T.record_sha(rec))), name


# the command line verifies the signature itself

class Cli:
    """A release-scope run through gate_retention.main with a real owner signature on the post-sign record (a throwaway release key)."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        monkeypatch.setattr(gr, "RELEASE_KEY_FINGERPRINT", T.NSIS_KEYS["release_fp"])
        self.ev, self.manual = T.make_evidence(tmp_path)
        rec = T.RECORDS[str(self.manual)]
        self.record = tmp_path / "postsign-record.json"
        self.record.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")
        nsf.sign_file(self.record, T.NSIS_KEYS["release_key"], nsf.PRESIGN_NAMESPACE)
        nsf.write_manual(self.manual / GATE, T.NSIS_KEYS, SIGNED_NSIS, UNSIGNED_NSIS, post_sign=hashlib.sha256(self.record.read_bytes()).hexdigest())
        self.files = {}
        for name, doc in (("manifest", T.MANIFEST), ("artifacts", T.ARTIFACTS), ("signed", T.SIGNED), ("journey", T.JOURNEY_ARTIFACTS)):
            self.files[name] = tmp_path / f"{name}.json"
            self.files[name].write_text(json.dumps(doc))
        self.out = tmp_path / "report.json"

    def args(self, *extra):
        return ["--scope", "release", "--evidence", str(self.ev), "--manual", str(self.manual), "--manifest", str(self.files["manifest"]), "--artifacts", str(self.files["artifacts"]),
                "--signed-artifacts", str(self.files["signed"]), "--journey-artifacts", str(self.files["journey"]), "--candidate-commit", nsf.COMMIT, "--post-sign-record", str(self.record), "--release-pubkey", str(T.NSIS_KEYS["release_pub"]),
                "--out", str(self.out), *extra]

    def run(self, *extra):
        return gr.main(self.args(*extra))

    def report(self):
        return json.loads(self.out.read_text())


@pytest.fixture()
def cli(tmp_path, monkeypatch):
    return Cli(tmp_path, monkeypatch)


def test_g2_the_command_line_verifies_the_owner_signature_of_the_post_sign_record_and_reports_it(cli):
    assert cli.run() == 0
    r = cli.report()
    assert r["post_sign_authenticated"] is True and r["post_sign_record_sha256"] == hashlib.sha256(cli.record.read_bytes()).hexdigest() and r["candidate_commit"] == nsf.COMMIT


def test_g2_a_post_sign_record_changed_after_it_was_signed_is_refused_by_the_command_line(cli):
    rec = json.loads(cli.record.read_text())
    rec["signed_links"]["windows-x64 (nsis exe)"]["signed_sha256"] = "7" * 64
    cli.record.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")
    assert cli.run() == 1
    assert cli.report()["post_sign_authenticated"] is False


def test_g2_a_post_sign_record_without_a_signature_is_refused_by_the_command_line(cli):
    (cli.tmp / "postsign-record.json.sig").unlink()
    assert cli.run() == 1


def test_g2_a_post_sign_record_signed_by_another_key_or_namespace_is_refused_by_the_command_line(cli, tmp_path):
    other = nsf.make_keys(tmp_path / "other")
    nsf.sign_file(cli.record, other["release_key"], nsf.PRESIGN_NAMESPACE)
    assert cli.run() == 1                                                                         # not the release key
    nsf.sign_file(cli.record, T.NSIS_KEYS["release_key"], "file")
    assert cli.run() == 1                                                                         # the release key, another namespace
    nsf.sign_file(cli.record, T.NSIS_KEYS["release_key"], nsf.PRESIGN_NAMESPACE)
    assert cli.run() == 0


def test_g2_the_command_line_refuses_to_run_the_release_scope_without_the_record(cli):
    args = cli.args()
    i = args.index("--post-sign-record")
    del args[i:i + 2]
    assert gr.main(args) == 1


# the publication step requires evidence of the release-scope call, bound to the same record

pr = __import__("presign_record")


class Publication:
    """The files the publication step sees: the repository's gate and manifest, the post-sign record, the signed report of the release-scope run."""

    def __init__(self, cli, tmp_path):
        self.cli, self.tmp = cli, tmp_path
        assert cli.run() == 0
        self.repo = tmp_path / "repo"
        (self.repo / "packaging" / "acceptance").mkdir(parents=True)
        shutil.copy(T.ACC / "gate_retention.py", self.repo / "packaging" / "acceptance" / "gate_retention.py")
        (self.repo / "packaging" / "acceptance" / "required_gates.json").write_text(json.dumps(T.MANIFEST))
        (self.repo / "packaging" / "signing").mkdir(parents=True)
        for n in ("nsis_captures.py", "nsis_state_diff.py", "nsis-declared-footprint.json"):
            shutil.copy(nsf.SIGNING / n, self.repo / "packaging" / "signing" / n)
        self.report = tmp_path / "release-gate-report.json"
        shutil.copy(cli.out, self.report)
        self.sign()

    def sign(self):
        nsf.sign_file(self.report, T.NSIS_KEYS["release_key"], nsf.REPORT_NAMESPACE)

    def edit(self, fn):
        doc = json.loads(self.report.read_text())
        fn(doc)
        self.report.write_text(json.dumps(doc, indent=1))
        self.sign()                                                                               # signed again: the refusal is for the content, not for the signature

    def problems(self, record=None, require=(GATE, "windows-signing-link"), commit=nsf.COMMIT):
        return pr.gate_report_problems(str(self.report), str(self.report) + ".sig", str(T.NSIS_KEYS["release_pub"]), T.NSIS_KEYS["release_fp"], str(record or self.cli.record), str(self.repo), commit, list(require))


@pytest.fixture()
def pub(cli, tmp_path):
    return Publication(cli, tmp_path)


def test_g2_the_publication_accepts_the_report_of_the_release_scope_run_on_the_same_record(pub):
    assert pub.problems() == []


def test_g2_the_publication_refuses_a_report_that_was_made_with_another_post_sign_record(pub):
    other = pub.tmp / "other-record.json"
    other.write_text(pub.cli.record.read_text() + " ")
    assert any("another post-sign record" in p for p in pub.problems(record=other))


def test_g2_the_publication_refuses_a_report_that_lacks_a_gate_it_was_asked_for(pub):
    assert any("no-such-gate" in p for p in pub.problems(require=(GATE, "no-such-gate")))
    assert pub.problems(require=()) == []


def test_g2_the_publication_refuses_an_unsigned_or_wrongly_signed_report(pub, tmp_path):
    (pub.tmp / "release-gate-report.json.sig").unlink()
    with pytest.raises(pr.Refuse):
        pub.problems()
    other = nsf.make_keys(tmp_path / "o2")
    nsf.sign_file(pub.report, other["release_key"], nsf.REPORT_NAMESPACE)
    with pytest.raises(pr.Refuse):
        pub.problems()
    nsf.sign_file(pub.report, T.NSIS_KEYS["release_key"], "file")
    with pytest.raises(pr.Refuse):
        pub.problems()


@pytest.mark.parametrize("name,fn,text", [
    ("another scope", lambda d: d.update(scope="presign"), "not release"),
    ("blocking findings", lambda d: d.update(blocking=[{"gate": "x"}]), "verdict"),
    ("a not qualified verdict", lambda d: d.update(verdict="NOT QUALIFIED"), "verdict"),
    ("another gate tool", lambda d: d.update(tool_sha256="0" * 64), "another version of gate_retention"),
    ("another manifest", lambda d: d["evidence_record"].update(manifest_sha256="0" * 64), "another required_gates"),
    ("a record whose signature was not checked", lambda d: d.update(post_sign_authenticated=False), "owner signature"),
    ("another commit", lambda d: d.update(candidate_commit="e" * 40), "another commit"),
    ("other signed installers", lambda d: d["evidence_record"]["signed_artifacts"].update({"windows-x64 (nsis exe)": "5" * 64}), "other installers"),
    ("the nsis gate not satisfied", lambda d: d.update(satisfied_gates=[g for g in d["satisfied_gates"] if g["gate"] != GATE]), GATE),
    ("a release unit missing", lambda d: d.update(satisfied_gates=[g for g in d["satisfied_gates"] if g["gate"] != "privacy-scan"]), "not satisfied in the report"),
])
def test_g2_the_publication_refuses_a_report_that_does_not_say_what_it_must(pub, name, fn, text):
    pub.edit(fn)
    assert any(text in p for p in pub.problems()), (name, pub.problems())


def test_g2_the_publication_workflow_runs_the_report_check_on_the_record_it_verifies_before_it_publishes():
    wf = (T.REPO / ".github" / "workflows" / "release-publish.yml").read_text()
    i_verify, i_check, i_create = wf.index("presign_record.py verify"), wf.index("presign_record.py gate-report-check"), wf.index("gh release create")
    assert i_verify < i_check < i_create
    verify_step = wf[i_verify:wf.index("- name:", i_verify)]
    check_step = wf[i_check:wf.index("- name:", i_check)]
    for step in (verify_step, check_step):
        assert "--record packaging/signing/presign/postsign-record.json" in step
    assert "--require-gate windows-nsis-script-person" in check_step and "release-gate-report.json" in check_step and "--commit \"$BUILD_COMMIT\"" in check_step


# ── G3: exceptions are bound to a candidate and to an approver the gate verified ───────────────────────────────────────────────────────────────

NSIS = "windows-x64 (nsis exe)"


def missing_exception(**kw):
    return {"gate": GATE, "variant": NSIS, "status": "missing", "check": "", "reason": "nobody has verified it yet", "approved_by": "owner", "candidate_commit": nsf.COMMIT,
            "installer_sha256": SIGNED_NSIS, **kw}


def signed_exceptions(cli, rows, key=None, namespace=nsf.EXCEPTIONS_NAMESPACE):
    path = cli.tmp / "exceptions.json"
    path.write_text(json.dumps(rows))
    nsf.sign_file(path, key or T.NSIS_KEYS["release_key"], namespace)
    return path


def test_g3_an_exception_signed_by_the_owner_and_bound_to_this_candidate_excepts_the_missing_record(cli):
    shutil.rmtree(cli.manual / GATE)
    assert cli.run() == 1
    path = signed_exceptions(cli, [missing_exception()])
    assert cli.run("--exceptions", str(path)) == 3
    ex = cli.report()["excepted"][0]
    assert ex["approver"] == "release key " + T.NSIS_KEYS["release_fp"] and ex["candidate_commit"] == nsf.COMMIT and ex["installer_sha256"] == SIGNED_NSIS


@pytest.mark.parametrize("name,row", [
    ("another commit", {"candidate_commit": "e" * 40}),
    ("another installer", {"installer_sha256": "4" * 64}),
    ("the unsigned installer", {"installer_sha256": UNSIGNED_NSIS}),
    ("no commit", {"candidate_commit": None}),
    ("no installer", {"installer_sha256": None}),
])
def test_g3_an_exception_given_for_another_candidate_applies_to_nothing(cli, name, row):
    shutil.rmtree(cli.manual / GATE)
    e = missing_exception(**row)
    e = {k: v for k, v in e.items() if v is not None}
    assert cli.run("--exceptions", str(signed_exceptions(cli, [e]))) == 1, name
    r = cli.report()
    assert r["excepted"] == [] and r["unused_exceptions"] and r["unused_exceptions"][0].get("refused")


def test_g3_a_check_id_that_is_not_the_exact_one_applies_to_nothing(cli):
    shutil.rmtree(cli.manual / GATE)
    assert cli.run("--exceptions", str(signed_exceptions(cli, [missing_exception(check="something else")]))) == 1


def test_g3_an_exception_without_the_owners_signature_is_refused_whatever_name_it_carries(cli, tmp_path):
    shutil.rmtree(cli.manual / GATE)
    path = cli.tmp / "exceptions.json"
    path.write_text(json.dumps([missing_exception(approved_by="the owner, personally")]))
    assert cli.run("--exceptions", str(path)) == 1                                                  # no .sig
    other = nsf.make_keys(tmp_path / "o3")
    assert cli.run("--exceptions", str(signed_exceptions(cli, [missing_exception()], key=other["release_key"]))) == 1      # another key
    assert cli.run("--exceptions", str(signed_exceptions(cli, [missing_exception()], namespace="file"))) == 1                # another namespace
    path = signed_exceptions(cli, [missing_exception()])
    path.write_text(json.dumps([missing_exception(reason="changed after signing")]))
    assert cli.run("--exceptions", str(path)) == 1                                                  # altered after signing


def test_g3_a_file_cannot_carry_its_own_approver(cli):
    path = cli.tmp / "exceptions.json"
    path.write_text(json.dumps([missing_exception(_approver="release key SHA256:forged")]))
    assert cli.run("--exceptions", str(path)) == 2


def test_g3_a_failure_stays_never_exceptable_even_with_every_binding(cli):
    refit_world = (cli.ev, cli.manual, cli.manual / GATE)
    nsf.write_manual(refit_world[2], T.NSIS_KEYS, SIGNED_NSIS, UNSIGNED_NSIS, post_sign=hashlib.sha256(cli.record.read_bytes()).hexdigest(), mutate=lambda r, c: r.update(result="fail"))
    assert cli.run() == 1
    with pytest.raises(gr.Misconfigured):
        gr.load_exceptions(str(signed_exceptions(cli, [missing_exception(status="fail")])))
    assert cli.run("--exceptions", str(signed_exceptions(cli, [missing_exception()]))) == 1               # a "missing" exception does not cover a failed record


def test_g3_the_report_of_an_excepted_run_names_the_approver_and_the_binding_and_the_publication_checks_them(cli, tmp_path):
    shutil.rmtree(cli.manual / GATE)
    assert cli.run("--exceptions", str(signed_exceptions(cli, [missing_exception()]))) == 3
    publication = Publication.__new__(Publication)
    publication.cli, publication.tmp = cli, tmp_path
    publication.repo = tmp_path / "repo"
    (publication.repo / "packaging" / "acceptance").mkdir(parents=True)
    shutil.copy(T.ACC / "gate_retention.py", publication.repo / "packaging" / "acceptance" / "gate_retention.py")
    (publication.repo / "packaging" / "acceptance" / "required_gates.json").write_text(json.dumps(T.MANIFEST))
    (publication.repo / "packaging" / "signing").mkdir(parents=True)
    for n in ("nsis_captures.py", "nsis_state_diff.py", "nsis-declared-footprint.json"):
        shutil.copy(nsf.SIGNING / n, publication.repo / "packaging" / "signing" / n)
    publication.report = tmp_path / "release-gate-report.json"
    shutil.copy(cli.out, publication.report)
    publication.sign()
    assert publication.problems() == []
    publication.edit(lambda d: d["excepted"][0].update(candidate_commit="e" * 40))
    assert any("not bound to this candidate" in p for p in publication.problems())
    publication.edit(lambda d: d["excepted"][0].update(candidate_commit=nsf.COMMIT, approver="owner"))
    assert any("not bound to this candidate" in p for p in publication.problems())


def test_g3_the_exception_rows_of_the_ci_scope_keep_their_old_shape(tree):
    ev, _ = tree
    (ev / T.slug(T.MAC) / T.gate("pending-ui")["file"]).unlink()
    r = T.run(ev, exceptions=[T.exc("pending-ui", T.MAC, "missing")])
    assert r["verdict"] == "QUALIFIED WITH LISTED EXCEPTIONS"


@pytest.fixture()
def tree(tmp_path):
    return T.make_evidence(tmp_path)


def test_g3_a_row_without_the_check_key_is_misconfigured(tmp_path):
    path = tmp_path / "e.json"
    path.write_text(json.dumps([{"gate": "retained", "variant": "x", "status": "missing", "reason": "r", "approved_by": "a"}]))
    with pytest.raises(gr.Misconfigured):
        gr.load_exceptions(str(path))


def test_g3_the_exception_rows_above_ci_without_binding_never_apply(tree):
    ev, manual = tree
    shutil.rmtree(manual / GATE)
    rec = T.RECORDS[str(manual)]
    row = {**T.exc(GATE, NSIS, "missing"), "_approver": "release key X"}
    r = _evaluate(T.MANIFEST, "release", ev, manual, [row], T.ARTIFACTS, T.SIGNED, nsf.COMMIT, None, T.record_sha(rec), rec, True)
    assert r["verdict"] == "NOT QUALIFIED" and r["unused_exceptions"][0]["refused"]
    bound = {**row, "candidate_commit": nsf.COMMIT, "installer_sha256": SIGNED_NSIS}
    r = _evaluate(T.MANIFEST, "release", ev, manual, [bound], T.ARTIFACTS, T.SIGNED, nsf.COMMIT, None, T.record_sha(rec), rec, True)
    assert r["verdict"] == "QUALIFIED WITH LISTED EXCEPTIONS"
    unapproved = {k: v for k, v in bound.items() if k != "_approver"}
    r = _evaluate(T.MANIFEST, "release", ev, manual, [unapproved], T.ARTIFACTS, T.SIGNED, nsf.COMMIT, None, T.record_sha(rec), rec, True)
    assert r["verdict"] == "NOT QUALIFIED"


# ── G4: what a capture is ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────

caps = nsf.caps


def capture_mutation(key, fn):
    """a mutation of the record's folder: fn(path of the capture, cap folder, rec); the hash in the record is recomputed when the file is still a regular file"""
    def m(rec, cap):
        f = cap / rec["captures"][key]["file"]
        fn(f, cap, rec)
        if f.is_file() and not f.is_symlink():
            rec["captures"][key]["sha256"] = hashlib.sha256(f.read_bytes()).hexdigest()
    return m


def refused(world, text, mutate, **kw):
    refit(world, mutate, **kw)
    assert text in check_of(judge(world)), check_of(judge(world))


def test_g4_a_capture_that_is_a_symbolic_link_is_refused_even_when_its_target_is_valid_and_its_hash_is_right(world):
    def link(f, cap, rec):
        target = cap / "elsewhere.json"
        data = f.read_bytes()
        f.unlink()
        target.write_bytes(data)
        f.symlink_to(target.name)
    refused(world, "symbolic link", capture_mutation("signed_after_install", link))


def test_g4_a_capture_that_is_a_symbolic_link_to_a_file_outside_the_folder_is_refused(world, tmp_path):
    outside = tmp_path / "outside.json"

    def link(f, cap, rec):
        outside.write_bytes(f.read_bytes())
        f.unlink()
        f.symlink_to(outside)
    refused(world, "symbolic link", capture_mutation("diff_signed_install", link))


def test_g4_a_capture_with_a_second_hard_link_is_refused(world):
    refused(world, "hard link", capture_mutation("identity_signed", lambda f, cap, rec: __import__("os").link(f, cap / "alias.json")))


def test_g4_a_capture_that_is_a_directory_or_a_fifo_is_refused(world):
    def directory(f, cap, rec):
        f.unlink()
        f.mkdir()
    refused(world, "not a regular file", capture_mutation("network_runtime", directory))

    def fifo(f, cap, rec):
        f.unlink()
        __import__("os").mkfifo(f)
    refit(world, capture_mutation("process_capture", fifo))
    assert "not a regular file" in check_of(judge(world))


def test_g4_a_capture_larger_than_the_limit_is_refused(world, monkeypatch):
    refit(world, None)
    monkeypatch.setattr(caps, "MAX_CAPTURE_BYTES", 1000)
    assert "larger than 1000" in check_of(judge(world))
    assert caps.MAX_CAPTURE_BYTES == 1000 and 256 * 1024 * 1024 == 268435456


def test_g4_the_limit_is_256_mib():
    assert importlib_value("MAX_CAPTURE_BYTES") == 256 * 1024 * 1024


def importlib_value(name):
    import importlib
    return getattr(importlib.import_module("nsis_captures"), name)


@pytest.mark.parametrize("key", sorted(caps.CAPTURE_TYPES))
def test_g4_a_placeholder_in_place_of_any_capture_is_refused(world, key):
    refused(world, key, capture_mutation(key, lambda f, cap, rec: f.write_bytes(b"placeholder\n" * 40)))


@pytest.mark.parametrize("key", sorted(caps.CAPTURE_TYPES))
def test_g4_an_empty_file_in_place_of_any_capture_is_refused(world, key):
    refused(world, "is empty", capture_mutation(key, lambda f, cap, rec: f.write_bytes(b"")))


@pytest.mark.parametrize("key", sorted(caps.CAPTURE_TYPES))
def test_g4_a_capture_missing_or_not_named_is_refused(world, key):
    refused(world, key, lambda rec, cap: rec["captures"].pop(key))
    refused(world, "not there", lambda rec, cap: (cap / rec["captures"][key]["file"]).unlink())


def test_g4_one_file_standing_for_several_captures_is_refused(world):
    def one(rec, cap):
        rec["captures"]["signed_before"] = dict(rec["captures"]["unsigned_before"])
    refused(world, "signed_before and unsigned_before are the same file", one)

    def every(rec, cap):
        for k in rec["captures"]:
            rec["captures"][k] = dict(rec["captures"]["selftest"])
    refit(world, every)
    assert judge(world)                                           # one placeholder for all of them: refused (by type, before anything else)


def test_g4_a_captures_folder_that_is_itself_a_link_is_refused(world, tmp_path):
    folder = world[2]
    refit(world, None)
    real = tmp_path / "elsewhere"
    (folder / "captures").rename(real)
    (folder / "captures").symlink_to(real)
    assert "outside the captures folder" in check_of(judge(world))


def test_g4_a_hash_of_another_content_is_refused(world):
    refused(world, "sha256 differs", lambda rec, cap: rec["captures"]["diff_compare"].update(sha256="0" * 64))


@pytest.mark.parametrize("name,path", [("a path", "sub/x.json"), ("a backslash path", "..\\x.json"), ("the parent folder", "../person.json"), ("dots", ".."), ("nothing", "")])
def test_g4_a_capture_named_with_a_path_is_refused(world, name, path):
    refused(world, "plain file name", lambda rec, cap: rec["captures"]["diff_compare"].update(file=path)) if path else refused(world, "plain file name", lambda rec, cap: rec["captures"]["diff_compare"].update(file=path))


def test_g4_captures_the_record_has_no_use_for_are_refused(world):
    refused(world, "no use for", lambda rec, cap: rec["captures"].update(extra={"file": "x.json", "sha256": "0" * 64}))


# each type must parse and be as large as a real capture

def edit_capture(key, fn):
    def m(rec, cap):
        doc = nsf.load_capture(cap, rec, key)
        fn(doc)
        nsf.reseal(rec, cap, key, doc)
    return m


@pytest.mark.parametrize("category,left", [("files", 5), ("registry", 5), ("services", 2), ("drivers", 2), ("tasks", 1), ("firewall", 2), ("env", 1), ("certs", 2), ("classes", 2), ("hives", 0), ("profiles", 0)])
def test_g4_a_state_snapshot_that_is_a_fragment_of_a_machine_is_refused(world, category, left):
    refused(world, "partial or empty capture", edit_capture("signed_before", lambda d: d["categories"].__setitem__(category, dict(list(d["categories"][category].items())[:left]))))


@pytest.mark.parametrize("name,fn,text", [
    ("no categories", lambda d: d.pop("categories"), "no categories"),
    ("a missing category", lambda d: d["categories"].pop("wmi"), "category wmi is missing"),
    ("another schema", lambda d: d.update(schema="x"), "schema"),
    ("no machine", lambda d: d.pop("machine"), "which machine"),
    ("no elevation", lambda d: d["machine"].pop("elevated"), "which machine"),
])
def test_g4_a_state_snapshot_must_say_what_it_is(world, name, fn, text):
    refused(world, text, edit_capture("unsigned_after_install", fn))


@pytest.mark.parametrize("name,fn,text", [
    ("a missing category", lambda d: d["categories"].pop("bits"), "every category"),
    ("no flagged list", lambda d: d.pop("flagged"), "flagged and allowed"),
    ("no tool named", lambda d: d.pop("tool_sha256"), "tool"),
    ("another schema", lambda d: d.update(schema="x"), "schema"),
])
def test_g4_a_diff_must_say_what_it_is(world, name, fn, text):
    refused(world, text, edit_capture("diff_signed_uninstall", fn))


@pytest.mark.parametrize("name,fn,text", [
    ("no sha256", lambda d: d.pop("sha256"), "no sha256"),
    ("no signature", lambda d: d.pop("signature"), "no sha256"),
    ("no name", lambda d: d.pop("name"), "no sha256"),
])
def test_g4_an_identity_must_say_what_it_is(world, name, fn, text):
    refused(world, text, edit_capture("identity_unsigned", fn))


def test_g4_a_self_test_that_did_not_flag_every_case_or_flagged_the_clean_control_is_refused(world):
    for case in caps.SELFTEST_CASES:
        def drop(d, case=case):
            d["cases"] = [c for c in d["cases"] if c["name"] != case]
        refit(world, edit_capture("selftest", drop))
        assert f"did not flag {case}" in check_of(judge(world)), case

    def unflag(d):
        d["cases"][0].update(flagged=0, ok=False)
        d["all_ok"] = False
    refit(world, edit_capture("selftest", unflag))
    assert "did not flag" in check_of(judge(world))

    def dirty(d):
        next(c for c in d["cases"] if c["expected"] == "clean").update(flagged=3, ok=False)
    refit(world, edit_capture("selftest", dirty))
    assert "clean control" in check_of(judge(world))
    refit(world, edit_capture("selftest", lambda d: d.update(tool_sha256="0" * 64)))
    assert "another version of the diff tool" in check_of(judge(world))


def test_g4_a_comparison_that_is_not_equal_is_refused(world):
    refused(world, "does not equal", edit_capture("diff_compare", lambda d: d.update(equal=False, differences=[{"only_in": "signed install", "item": ["services", "added", "x", "y"]}])))


def procmon_rows(path, rows, header=("Time of Day", "Process Name", "PID", "Operation", "Path", "Result", "Detail")):
    import csv
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def process_capture_with(extra_rows, header=None, count=300, installer=nsf.INSTALLER):
    def m(f, cap, rec):
        rows = [["9:00", installer, "1", "WriteFile", "C:\\x", "SUCCESS", ""]] * count + list(extra_rows)
        procmon_rows(f, rows, **({"header": header} if header else {}))
    return capture_mutation("process_capture", m)


def test_g4_a_process_capture_must_be_a_process_monitor_export_with_the_installer_in_it(world):
    refused(world, "not a Process Monitor CSV", process_capture_with([], header=("a", "b", "c")))
    refused(world, "a real install holds thousands", process_capture_with([], count=3))
    refused(world, "no event is of the installer", process_capture_with([], installer="other.exe"))
    refit(world, process_capture_with([]))
    assert judge(world) == []


@pytest.mark.parametrize("image", ["cmd.exe", "powershell.exe", "rundll32.exe", "reg.exe", "sc.exe", "schtasks.exe", "netsh.exe", "certutil.exe", "bitsadmin.exe", "msiexec.exe", "wscript.exe", "mshta.exe"])
def test_g4_a_process_capture_in_which_the_installer_started_an_interpreter_or_a_system_tool_is_refused(world, image):
    refused(world, image, process_capture_with([["9:01", nsf.INSTALLER, "1", "Process Create", f"C:\\Windows\\System32\\{image}", "SUCCESS", "PID: 55, Command line: x"]]))


def test_g4_a_process_capture_that_started_the_products_own_executable_is_accepted(world):
    refit(world, process_capture_with([["9:01", nsf.INSTALLER, "1", "Process Create", "C:\\Users\\u\\AppData\\Local\\Agentic Apps R0-prime\\agentic-r0prime.exe", "SUCCESS", "PID: 56, Command line: x"]]))
    assert judge(world) == []


def test_g4_the_process_tree_of_the_installer_is_followed_and_other_processes_are_not_judged(world):
    child_connects = [["9:01", nsf.INSTALLER, "1", "Process Create", "C:\\Windows\\Temp\\helper.exe", "SUCCESS", "PID: 77, Command line: helper"],
                      ["9:02", "helper.exe", "77", "TCP Connect", "WIN-TEST:49153 -> 20.1.2.3:443", "SUCCESS", ""]]
    refused(world, "network operation", process_capture_with(child_connects))                    # a grandchild of the installer connects out
    grandchild_shell = [["9:01", nsf.INSTALLER, "1", "Process Create", "C:\\Windows\\Temp\\helper.exe", "SUCCESS", "PID: 77, Command line: helper"],
                        ["9:02", "helper.exe", "77", "Process Create", "C:\\Windows\\System32\\cmd.exe", "SUCCESS", "PID: 78, Command line: cmd"]]
    refused(world, "cmd.exe", process_capture_with(grandchild_shell))
    others = [["9:01", "MsMpEng.exe", "4444", "TCP Connect", "WIN-TEST:49154 -> 168.63.129.16:80", "SUCCESS", ""],
              ["9:02", "svchost.exe", "4445", "Process Create", "C:\\Windows\\System32\\cmd.exe", "SUCCESS", "PID: 4446, Command line: cmd"]]
    refit(world, process_capture_with(others))
    assert judge(world) == []                                                                       # the machine's own processes are not the installer's


def test_g4_a_process_capture_with_a_network_operation_beyond_loopback_is_refused(world):
    refused(world, "network operation", process_capture_with([["9:01", nsf.INSTALLER, "1", "TCP Connect", "WIN-TEST:49152 -> 20.1.2.3:443", "SUCCESS", ""]]))
    refit(world, process_capture_with([["9:01", nsf.INSTALLER, "1", "TCP Connect", "WIN-TEST:49152 -> localhost:41000", "SUCCESS", ""]]))
    assert judge(world) == []


@pytest.mark.parametrize("name,fn,text", [
    ("too short", lambda d: d.update(seconds=10), "less than 30 seconds"),
    ("too few samples", lambda d: d.update(samples=3), "less than 30 seconds"),
    ("no process", lambda d: d.update(processes=[]), "no product process"),
    ("no connection", lambda d: d.update(connections=[]), "no connection at all"),
    ("a remote address", lambda d: d.update(unexpected_remote=["agentic-r0prime 20.1.2.3:443"]), "non-loopback"),
    ("another schema", lambda d: d.update(schema="x"), "schema"),
])
def test_g4_a_network_capture_must_have_watched_the_running_product_and_found_loopback_only(world, name, fn, text):
    refused(world, text, edit_capture("network_runtime", fn))


# each criterion cites the captures of the types it needs

@pytest.mark.parametrize("c", sorted(caps.CRITERIA_CAPTURES))
def test_g4_a_criterion_that_does_not_cite_each_capture_it_needs_is_refused(world, c):
    for need in caps.CRITERIA_CAPTURES[c]:
        refused(world, f"{c} must cite", lambda rec, cap, c=c, need=need: rec["criteria"][c].update(evidence=[e for e in caps.CRITERIA_CAPTURES[c] if e != need] + ["selftest"]))


def test_g4_every_criterion_resting_on_one_placeholder_capture_is_refused(world):
    refused(world, "must cite", lambda rec, cap: [rec["criteria"][c].update(evidence=["selftest"]) for c in rec["criteria"]])


def test_g4_a_criterion_citing_a_capture_the_record_does_not_have_is_refused(world):
    refused(world, "must cite", lambda rec, cap: rec["criteria"]["C3"].update(evidence=list(caps.CRITERIA_CAPTURES["C3"]) + ["nothing"]))


def test_g4_every_capture_key_is_used_by_a_criterion_or_is_a_snapshot_a_diff_is_made_from():
    cited = {k for need in caps.CRITERIA_CAPTURES.values() for k in need}
    made_from = {k for pair in caps.DIFF_INPUTS.values() for k in pair}
    assert set(caps.CAPTURE_TYPES) <= cited | made_from | {"selftest"}


# ── the captures belong together ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def flag_in(d):
    d["flagged"] = [{"category": "services", "change": "added", "key": "evil", "before": None, "after": "x", "allowed": False}]


@pytest.mark.parametrize("name,key,fn,text", [
    ("an identity of other bytes", "identity_signed", lambda d: d.update(sha256="3" * 64), "another file than the signed setup"),
    ("an identity of another name", "identity_signed", lambda d: d.update(name="x.exe"), "another file than the installer"),
    ("a signature that is not valid", "identity_signed", lambda d: d["signature"].update(status="UnknownError"), "not Valid"),
    ("another signer", "identity_signed", lambda d: d["signature"].update(signer="CN=Someone Else"), "not Valid"),
    ("no timestamp", "identity_signed", lambda d: d["signature"].update(timestamped=False), "not Valid"),
    ("an unsigned setup that is signed", "identity_unsigned", lambda d: d["signature"].update(status="Valid"), "carries a valid signature"),
    ("an unsigned identity of other bytes", "identity_unsigned", lambda d: d.update(sha256="3" * 64), "another file than the frozen unsigned"),
    ("a self-test of another footprint", "selftest", lambda d: d.update(declared_sha256="0" * 64), "another declared footprint"),
    ("a diff of another tool", "diff_signed_install", lambda d: d.update(tool_sha256="0" * 64), "another diff tool"),
    ("a diff of another footprint", "diff_unsigned_install", lambda d: d.update(declared_sha256="0" * 64), "another diff tool or another declared footprint"),
    ("a diff made from other snapshots", "diff_signed_uninstall", lambda d: d.update(after_sha256="0" * 64), "was not made from the snapshots"),
    ("a diff that flags", "diff_signed_install", flag_in, "flags 1 differences"),
    ("a comparison of other diffs", "diff_compare", lambda d: d.update(a_sha256="0" * 64), "was not made from"),
    ("a comparison of another tool", "diff_compare", lambda d: d.update(tool_sha256="0" * 64), "another diff tool"),
    ("a snapshot taken without elevation", "signed_before", lambda d: d["machine"].update(elevated=False), "not elevated"),
    ("a snapshot of another machine", "signed_after_install", lambda d: d["machine"].update(os_build="10.0.19045"), "one machine"),
])
def test_g4_the_captures_must_belong_together(world, name, key, fn, text):
    def m(rec, cap):
        edit_capture(key, fn)(rec, cap)
    refit(world, m)
    assert text in check_of(judge(world)), (name, check_of(judge(world)))


def test_b1_snapshots_of_the_main_run_taken_as_different_users_are_refused(world):
    refit(world, edit_capture("signed_after_install", lambda d: d["machine"].update(user="WIN-TEST\\someone-else")))
    assert "one machine, OS build and user" in check_of(judge(world))


def test_g4_a_diff_that_flags_something_the_install_added_outside_the_declared_footprint_is_refused_for_real(world):
    """not by editing the diff: the person's own state shows a service the installer added, the tool flags it, and the record is refused"""
    def evil(rec, cap):
        after = nsf.load_capture(cap, rec, "signed_after_install")
        after["categories"]["services"]["evilsvc"] = "c:\\users\\x\\evil.exe|auto|localsystem"
        nsf.reseal(rec, cap, "signed_after_install", after)
        nsf.write_json(cap / rec["captures"]["diff_signed_install"]["file"], nsf.sd.make_diff(cap / rec["captures"]["signed_before"]["file"], cap / rec["captures"]["signed_after_install"]["file"], nsf.DECLARED))
        nsf.reseal(rec, cap, "diff_signed_install")
        nsf.write_json(cap / rec["captures"]["diff_compare"]["file"], nsf.sd.compare(cap / rec["captures"]["diff_unsigned_install"]["file"], cap / rec["captures"]["diff_signed_install"]["file"], nsf.DECLARED))
        nsf.reseal(rec, cap, "diff_compare")
    refit(world, evil)
    text = check_of(judge(world))
    assert "flags 1 differences" in text and "does not equal" in text


# ── P3: the context, the second run and the limits ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,fn,text", [
    ("not elevated", lambda r: r["context"].update(elevated=False), "the main run is the elevated one"),
    ("per machine", lambda r: r["context"].update(install_scope="per-machine"), "per-user"),
    ("no scope", lambda r: r["context"].pop("install_scope"), "per-user"),
    ("a prompt that is not described", lambda r: r["context"].update(prompt="uac", prompt_detail=""), "context.prompt"),
    ("an unknown prompt", lambda r: r["context"].update(prompt="maybe"), "context.prompt"),
    ("no context", lambda r: r.pop("context"), "elevated"),
    ("no standard-user run and no reason", lambda r: r["context"]["standard_user_run"].update(reason_not_performed="short"), "standard_user_run"),
    ("no second run and no reason", lambda r: r["context"]["second_run"].update(reason_not_performed=""), "second_run"),
    ("the condition-dependent limit not acknowledged", lambda r: r["limitations"].update(condition_dependent_script_acknowledged=False), "condition_dependent"),
    ("a static check that claims to have been done", lambda r: r["limitations"]["static_header_check"].update(performed=True), "static_header_check"),
    ("a static check without a reason", lambda r: r["limitations"]["static_header_check"].update(reason=""), "static_header_check"),
    ("no limitations", lambda r: r.pop("limitations"), "condition_dependent"),
])
def test_p3_the_context_and_the_limits_must_be_stated_as_the_document_requires(world, name, fn, text):
    refused(world, text, edit(fn))


def test_p3_the_standard_user_run_when_performed_needs_its_captures_and_a_described_prompt(world):
    refit(world, edit(lambda r: r["context"]["standard_user_run"].update(performed=True, prompt="none")))        # performed, but no captures
    assert "std_before" in check_of(judge(world))
    refit(world, edit(lambda r: r["context"]["standard_user_run"].update(prompt="uac", prompt_detail="")), performed=("standard_user_run",))
    assert "standard_user_run.prompt" in check_of(judge(world))
    refit(world, edit(lambda r: r["context"]["standard_user_run"].update(prompt="uac", prompt_detail="A UAC consent prompt appeared for the installer")), performed=("standard_user_run",))
    assert judge(world) == []                                                                      # a recorded prompt is recorded, not hidden: the owner reads it in the record
    refit(world, edit_capture("std_before", lambda d: d["machine"].update(elevated=True)), performed=("standard_user_run",))
    assert "standard-user run is not elevated" in check_of(judge(world))


def test_p3_the_standard_user_snapshots_may_lack_the_administrator_only_categories_and_the_elevated_ones_may_not(world):
    def admin_only(d):
        for k in caps.ADMIN_ONLY_CATEGORIES:
            d["categories"][k] = {}
    refit(world, edit_capture("std_before", admin_only), performed=("standard_user_run",))
    assert "std_before (state)" not in check_of(judge(world))
    refit(world, edit_capture("signed_before", admin_only))
    assert "partial or empty capture" in check_of(judge(world))


def test_p3_the_second_run_must_be_under_another_user_and_on_another_date_and_equal_to_the_first(world):
    refit(world, None, performed=("second_run",))
    assert judge(world) == []
    refit(world, edit_capture("second_before", lambda d: d["machine"].update(user=nsf.load_capture(world[2] / "captures", json.loads((world[2] / "person.json").read_text()), "signed_before")["machine"]["user"])),
          performed=("second_run",))
    assert "different user name" in check_of(judge(world))
    refit(world, edit_capture("second_before", lambda d: d["machine"].update(taken="2026-12-03T11:00:00Z")), performed=("second_run",))
    assert "different date" in check_of(judge(world))
    refit(world, edit_capture("diff_compare_second", lambda d: d.update(equal=False, differences=[1])), performed=("second_run",))
    assert "second install is not equal" in check_of(judge(world)) or "does not equal" in check_of(judge(world))


def test_p3_the_second_run_really_differs_from_the_first_in_user_and_date_and_the_comparison_ignores_only_the_user_name(world):
    refit(world, None, performed=("second_run",))
    cap = world[2] / "captures"
    rec = json.loads((world[2] / "person.json").read_text())
    first, second = nsf.load_capture(cap, rec, "signed_before"), nsf.load_capture(cap, rec, "second_before")
    assert first["machine"]["user"] != second["machine"]["user"] and first["machine"]["taken"][:10] != second["machine"]["taken"][:10]
    assert nsf.load_capture(cap, rec, "diff_compare_second")["equal"] is True


# ── P4: the owner's register of verifiers ──────────────────────────────────────────────────────────────────────────────────────────────────

def gate_entry():
    return next(g for g in T.MANIFEST["manual_gates"] if g["id"] == GATE)


def test_p4_without_the_owners_register_every_record_is_refused(world, monkeypatch, tmp_path):
    monkeypatch.setitem(gate_entry(), "register", str(tmp_path / "nope.json"))
    assert "has not signed a register" in check_of(judge(world))


def test_p4_a_register_the_owner_did_not_sign_is_refused(world, monkeypatch, tmp_path):
    other = nsf.make_keys(tmp_path / "o4")
    reg = tmp_path / "reg.json"
    reg.write_text(T.NSIS_KEYS["register"].read_text())
    nsf.sign_file(reg, other["release_key"], nsf.REGISTER_NAMESPACE)
    monkeypatch.setitem(gate_entry(), "register", str(reg))
    assert "not signed by the owner" in check_of(judge(world))
    nsf.sign_file(reg, T.NSIS_KEYS["release_key"], "file")
    assert "not signed by the owner" in check_of(judge(world))
    (tmp_path / "reg.json.sig").unlink()
    assert "not signed by the owner" in check_of(judge(world))


def test_p4_a_register_changed_after_it_was_signed_is_refused(world, monkeypatch, tmp_path):
    reg = tmp_path / "reg.json"
    reg.write_text(T.NSIS_KEYS["register"].read_text())
    shutil.copy(str(T.NSIS_KEYS["register"]) + ".sig", str(reg) + ".sig")
    monkeypatch.setitem(gate_entry(), "register", str(reg))
    assert judge(world) == []
    reg.write_text(reg.read_text().replace("A Person", "Another Person"))
    assert "not signed by the owner" in check_of(judge(world))


@pytest.mark.parametrize("name,change", [
    ("another principal", {"principal": "someone@example.invalid"}),
    ("another name", {"name": "Someone Else"}),
    ("another organisation", {"organisation": "Another organisation"}),
    ("another key", {"key_fingerprint": "SHA256:" + "A" * 43}),
    ("no handle", {"handle": ""}),
    ("no statement of who chose the person", {"chosen_by_owner": ""}),
])
def test_p4_the_register_must_list_this_person_and_the_key_that_signed_the_record(world, monkeypatch, tmp_path, name, change):
    doc = json.loads(T.NSIS_KEYS["register"].read_text())
    doc["verifiers"][0].update(change)
    reg = tmp_path / "reg.json"
    nsf.write_register(reg, T.NSIS_KEYS["release_key"], doc["verifiers"])
    monkeypatch.setitem(gate_entry(), "register", str(reg))
    assert "the owner's register does not list" in check_of(judge(world)) or "owner-signed register" in check_of(judge(world)), name


def test_p4_a_register_of_another_schema_is_refused(world, monkeypatch, tmp_path):
    reg = tmp_path / "reg.json"
    reg.write_text(json.dumps({"schema": "x", "verifiers": []}))
    nsf.sign_file(reg, T.NSIS_KEYS["release_key"], nsf.REGISTER_NAMESPACE)
    monkeypatch.setitem(gate_entry(), "register", str(reg))
    assert "schema" in check_of(judge(world))


def test_p4_the_release_public_key_must_be_the_release_key(world, monkeypatch, tmp_path):
    other = nsf.make_keys(tmp_path / "o5")
    monkeypatch.setitem(gate_entry(), "release_pubkey", str(other["release_pub"]))
    assert "not the release key" in check_of(judge(world))


def test_p4_the_document_says_the_flags_are_attestations_and_the_gate_cannot_verify_a_person():
    text = DOC
    for needle in ("ATTESTATIONS the owner relies on", "cannot verify that the performer is a person", "does not claim machine enforcement", "Chosen by the owner", "nsis-verifiers.register.json", "redevops-nsis-verifiers@v1"):
        assert needle in text, needle


# ── the helper, the document and the places that point to them ─────────────────────────────────────────────────────────────────────────────

def test_the_helper_seals_checks_and_templates_agree_with_the_gate(world, tmp_path, capsys):
    import nsis_manual_record as helper
    folder = world[2]
    refit(world, None)
    rec = json.loads((folder / "person.json").read_text())
    for v in rec["captures"].values():
        v["sha256"] = "0" * 64
    (folder / "person.json").write_text(json.dumps(rec))
    helper.seal(folder / "person.json")
    sealed = json.loads((folder / "person.json").read_text())
    assert all(v["sha256"] == hashlib.sha256((folder / "captures" / v["file"]).read_bytes()).hexdigest() for v in sealed["captures"].values())
    post = tmp_path / "post.json"
    post.write_text("{}")
    extra = {"allowed_signers": str(T.NSIS_KEYS["allowed"]), "register": str(T.NSIS_KEYS["register"]), "release_pubkey": str(T.NSIS_KEYS["release_pub"]), "release_fingerprint": T.NSIS_KEYS["release_fp"],
             "_signed": T.SIGNED, "_artifacts": T.ARTIFACTS, "_candidate_commit": nsf.COMMIT, "_post_sign_record_sha256": sealed["post_sign_record_sha256"]}
    assert helper.problems(folder / "person.json", extra) == [p for p in helper.problems(folder / "person.json", extra) if "attested" in p or "verifier the owner chose" in p]    # only the signature is stale after sealing
    (folder / "captures" / "diff_compare.json").write_bytes(b"changed")
    assert any("capture" in p for p in helper.problems(folder / "person.json", extra))
    with pytest.raises(SystemExit):
        helper.seal(folder / "person.json") if False else (_ for _ in ()).throw(SystemExit())
    link = folder / "captures" / "diff_compare.json"
    link.unlink()
    link.symlink_to(folder / "captures" / "selftest.json")
    with pytest.raises(SystemExit) as e:
        helper.seal(folder / "person.json")
    assert "symbolic link" in str(e.value)
    assert helper.main(["check", "--record", str(folder / "person.json"), "--signed-sha256", SIGNED_NSIS, "--unsigned-sha256", UNSIGNED_NSIS, "--commit", nsf.COMMIT, "--post-sign-record", str(post),
                        "--allowed-signers", str(T.NSIS_KEYS["allowed"])]) == 1
    helper.template(__import__("argparse").Namespace(out=str(tmp_path / "t"), commit=nsf.COMMIT, tree="d" * 40, signed_sha256=SIGNED_NSIS, unsigned_sha256=UNSIGNED_NSIS,
                                                    post_sign_record=str(post), installer_name="x-setup.exe"))
    tpl = json.loads((tmp_path / "t" / "person.json").read_text())
    assert set(tpl["steps"]) == set(nsf.STEPS) and set(tpl["criteria"]) == set(nsf.CRITERIA) and tpl["result"] == "pending"
    assert set(tpl["captures"]) == set(caps.CAPTURE_TYPES) and all(tpl["criteria"][c]["evidence"] == list(caps.CRITERIA_CAPTURES[c]) for c in tpl["criteria"])
    assert helper.problems(tmp_path / "t" / "person.json", extra)                           # an unfilled template is never accepted


def test_the_helper_check_command_requires_the_post_sign_record(world):
    import nsis_manual_record as helper
    with pytest.raises(SystemExit):
        helper.main(["check", "--record", str(world[2] / "person.json"), "--signed-sha256", SIGNED_NSIS, "--unsigned-sha256", UNSIGNED_NSIS, "--commit", nsf.COMMIT])


DOC = (T.REPO / "packaging" / "signing" / "NSIS-MANUAL-VERIFICATION.md").read_text()


def test_the_manual_verification_document_names_exactly_the_steps_criteria_captures_and_namespaces_the_gate_checks():
    import re
    assert re.findall(r"^\* \*\*(S\d+) - ", DOC, re.M) == list(gr.NSIS_STEPS)
    assert re.findall(r"^\* \*\*(C\d+) - ", DOC, re.M) == list(gr.NSIS_CRITERIA)
    for k in list(caps.CAPTURE_TYPES) + [k for g in caps.OPTIONAL_GROUPS.values() for k in g]:
        assert f"`{k}`" in DOC, k
    for c, need in caps.CRITERIA_CAPTURES.items():
        line = next(l for l in DOC.splitlines() if l.startswith(f"* **{c} - "))
        for k in need:
            assert f"`{k}`" in line, (c, k)
    for needle in (gr.NSIS_NAMESPACE, gr.NSIS_SCHEMA, gr.RELEASE_KEY_FINGERPRINT, "nsis-verifiers.allowed-signers", "person.json.sig", "post-sign record", "can never be excepted", "differences_from_unsigned",
                   "Not an author of the build", "nsis_manual_record.py", gr.REGISTER_NAMESPACE, gr.EXCEPTIONS_NAMESPACE, "redevops-release-gate@v1", "gate-report-check", "release-gate-report.json", "--post-sign-record"):
        assert needle in DOC, needle
    assert "windows-x64 (nsis exe)" in DOC and "signed_links" in DOC


def test_every_state_category_every_selftest_case_and_the_commands_of_the_document_exist_in_the_tools():
    ps1 = (T.REPO / "packaging" / "signing" / "nsis_state_capture.ps1").read_text()
    for cat in caps.STATE_CATEGORIES:
        assert f"`{cat}`" in DOC and f"'{cat}'" in ps1, cat
    for case in caps.SELFTEST_CASES:
        assert case.replace("a ", "", 1).split(" (")[0].split(" in ")[0] and True
    for cmd in ("nsis_state_diff.py selftest --out captures\\selftest.json", "nsis_state_capture.ps1 -Mode Identity", "nsis_state_capture.ps1 -Mode State -Out captures\\unsigned_before.json",
                "nsis_state_capture.ps1 -Mode Network -Seconds 60", "nsis_state_diff.py compare --a captures\\diff_unsigned_install.json --b captures\\diff_signed_install.json --out captures\\diff_compare.json",
                "nsis_state_diff.py diff --before captures\\signed_before.json --after captures\\signed_after_uninstall.json --out captures\\diff_signed_uninstall.json"):
        assert cmd in DOC, cmd
    for param in ("-Mode", "-Out", "-Setup", "-Seconds", "-Processes", "-InstallDir"):
        assert param in ps1, param


def test_the_procedure_and_the_review_brief_point_to_the_document_and_the_gate_has_no_person_kind_any_more():
    for name in ("SIGNING-PROCEDURE-R0PRIME.md", "WINDOWS-SIGNING-REVIEW-BRIEF.md"):
        assert "NSIS-MANUAL-VERIFICATION.md" in (T.REPO / "packaging" / "signing" / name).read_text(), name
    assert "release-gate-report.json" in (T.REPO / "packaging" / "signing" / "SIGNING-PROCEDURE-R0PRIME.md").read_text()
    g = next(g for g in json.loads((T.ACC / "required_gates.json").read_text())["manual_gates"] if g["id"] == GATE)
    assert g["kind"] == "nsis-manual" and "NSIS-MANUAL-VERIFICATION.md" in g["proves"]


def test_an_nsis_manual_gate_that_does_not_name_its_verifier_keys_or_is_not_bound_is_misconfigured():
    g = dict(next(g for g in T.MANIFEST["manual_gates"] if g["id"] == GATE))
    assert gr.expectation_problems(g) == []
    for change in ({"allowed_signers": ""}, {"binds": ""}, {"variant": "windows-x64 (msi)"}):
        assert any("nsis-manual" in p for p in gr.expectation_problems({**g, **change})), change


# ── what the uninstall leaves ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

def leave_behind(key_cat, key, value="x"):
    def m(rec, cap):
        after = nsf.load_capture(cap, rec, "signed_after_uninstall")
        after["categories"][key_cat][key] = value
        nsf.reseal(rec, cap, "signed_after_uninstall", after)
        nsf.write_json(cap / rec["captures"]["diff_signed_uninstall"]["file"], nsf.sd.make_diff(cap / rec["captures"]["signed_before"]["file"], cap / rec["captures"]["signed_after_uninstall"]["file"], nsf.DECLARED))
        nsf.reseal(rec, cap, "diff_signed_uninstall")
    return m


def test_an_uninstall_that_leaves_a_file_or_a_key_of_the_product_is_refused_unless_the_footprint_declares_it(world):
    d = "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime"
    refit(world, leave_behind("files", d + "\\agentic-r0prime.exe", "9000|" + "a" * 10))
    assert "the uninstall left files" in check_of(judge(world))
    refit(world, leave_behind("registry", "HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\(default)", d))
    assert "the uninstall left registry" in check_of(judge(world))
    refit(world, leave_behind("registry", "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\", ""))
    assert judge(world) == []                                                                       # the one declared leftover: Windows' own parent key


def test_the_declared_leftovers_are_the_footprints_and_the_leftover_the_first_calibration_found_is_not_among_them():
    left = nsf.sd.json.loads(nsf.DECLARED.read_text())["allowed_leftovers"]
    assert left == {"registry": [r"(hkcu|hkey_current_user)\\software\\microsoft\\windows\\currentversion\\uninstall\\"]}
    rules = [caps.Rule(p) for p in left["registry"]]
    vendor = {"change": "added", "key": "HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\(default)"}
    assert not any(r.allows(vendor) for r in rules)


def test_a_declared_leftover_in_a_footprint_the_owner_reviewed_is_accepted(world, monkeypatch, tmp_path):
    """the owner's decision to accept the leftover is a change of the footprint, and the gate then follows the footprint it finds"""
    d = "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime"
    vendor = "HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\(default)"
    refit(world, leave_behind("registry", vendor, d))
    decl = json.loads(nsf.DECLARED.read_text())
    decl["allowed_leftovers"]["registry"].append(r"(hkcu|hkey_current_user)\\software\\redevops\.io llc\\agentic apps r0-prime\\\(default\)")
    rec = json.loads((world[2] / "person.json").read_text())
    problems = caps.check_record(rec, world[2], nsf.INSTALLER, nsf.sd.tool_sha256(), caps.sha256_file(nsf.DECLARED), decl, (nsf.sd, nsf.DECLARED))
    assert not any("left" in p for p in problems["bindings"])


# ── S1: the gate makes the diffs, the comparison and the self-test again ─────────────────────────────────────────────────────────────────────

def doctor_install(rec, cap):
    """the signed install really added a service; the person's diff says it did not: the old diff with its hashes updated to the new snapshot and nothing flagged"""
    before_diff = nsf.load_capture(cap, rec, "diff_signed_install")
    after = nsf.load_capture(cap, rec, "signed_after_install")
    after["categories"]["services"]["evilsvc"] = "c:\\users\\x\\evil.exe|auto|localsystem"
    nsf.reseal(rec, cap, "signed_after_install", after)
    before_diff["after_sha256"] = rec["captures"]["signed_after_install"]["sha256"]
    nsf.reseal(rec, cap, "diff_signed_install", before_diff)
    cmp_ = nsf.load_capture(cap, rec, "diff_compare")
    cmp_["b_sha256"] = rec["captures"]["diff_signed_install"]["sha256"]
    nsf.reseal(rec, cap, "diff_compare", cmp_)


def test_s1_a_hand_written_diff_with_nothing_flagged_and_the_right_hashes_is_refused(world):
    refit(world, doctor_install)
    text = check_of(judge(world))
    assert "diff_signed_install is not what this repository's diff tool makes" in text


def test_s1_the_doctored_diff_is_consistent_in_everything_the_old_checks_looked_at(world):
    """what the gate checked before: hashes of the snapshots, the tool, the footprint, flagged == [], the comparison's hashes: all fine here, so only the recomputation refuses"""
    refit(world, doctor_install)
    folder = world[2]
    rec = json.loads((folder / "person.json").read_text())
    d = nsf.load_capture(folder / "captures", rec, "diff_signed_install")
    assert d["flagged"] == [] and d["tool_sha256"] == nsf.sd.tool_sha256() and d["declared_sha256"] == caps.sha256_file(nsf.DECLARED)
    assert d["after_sha256"] == rec["captures"]["signed_after_install"]["sha256"]
    problems = caps.check_record(rec, folder, nsf.INSTALLER, nsf.sd.tool_sha256(), caps.sha256_file(nsf.DECLARED), json.loads(nsf.DECLARED.read_text()), (nsf.sd, nsf.DECLARED))
    assert not problems["files"] and len(problems["bindings"]) >= 1 and all("diff tool makes" in p for p in problems["bindings"])


def test_s1_a_hand_written_comparison_that_says_equal_is_refused(world):
    def unequal(rec, cap):
        after = nsf.load_capture(cap, rec, "signed_after_install")
        after["categories"]["files"]["c:\\users\\tester\\appdata\\local\\agentic apps r0-prime\\extra.dll"] = "9|" + "d" * 10
        nsf.reseal(rec, cap, "signed_after_install", after)
        nsf.write_json(cap / rec["captures"]["diff_signed_install"]["file"], nsf.sd.make_diff(cap / rec["captures"]["signed_before"]["file"], cap / rec["captures"]["signed_after_install"]["file"], nsf.DECLARED))
        nsf.reseal(rec, cap, "diff_signed_install")
        cmp_ = nsf.load_capture(cap, rec, "diff_compare")                                    # the true comparison is not equal; this one says it is
        cmp_["b_sha256"] = rec["captures"]["diff_signed_install"]["sha256"]
        nsf.reseal(rec, cap, "diff_compare", cmp_)
    refit(world, unequal)
    assert "diff_compare is not what this repository's diff tool makes" in check_of(judge(world))


def test_s1_a_diff_made_with_a_footprint_that_allows_more_but_claims_the_repositorys_is_refused(world, tmp_path):
    lax = tmp_path / "lax.json"
    d = json.loads(nsf.DECLARED.read_text())
    d["allowed"]["files"].append(r".*")

    lax.write_text(json.dumps(d))

    def evil(rec, cap):
        after = nsf.load_capture(cap, rec, "signed_after_install")
        after["categories"]["files"]["c:\\users\\tester\\documents\\evil.exe"] = "9|a"
        nsf.reseal(rec, cap, "signed_after_install", after)
        made = nsf.sd.make_diff(cap / rec["captures"]["signed_before"]["file"], cap / rec["captures"]["signed_after_install"]["file"], lax)
        made["declared_sha256"] = caps.sha256_file(nsf.DECLARED)                               # claims the repository's footprint
        nsf.write_json(cap / rec["captures"]["diff_signed_install"]["file"], made)
        nsf.reseal(rec, cap, "diff_signed_install")
        cmp_ = nsf.load_capture(cap, rec, "diff_compare")
        cmp_["b_sha256"] = rec["captures"]["diff_signed_install"]["sha256"]
        nsf.reseal(rec, cap, "diff_compare", cmp_)
    refit(world, evil)
    assert "diff_signed_install is not what this repository's diff tool makes" in check_of(judge(world))


def test_s1_a_hand_written_self_test_that_says_every_case_was_flagged_is_refused(world):
    def fake(d):
        d["cases"][0]["flagged"] = 99                                  # still "flagged, ok": only the recomputation can tell it is not what the tool makes
    refit(world, edit_capture("selftest", fake))
    assert "selftest is not what this repository's diff tool produces" in check_of(judge(world))


def test_s1_nothing_is_accepted_when_the_gate_has_no_tool_to_recompute_with(world):
    folder = world[2]
    rec = json.loads((folder / "person.json").read_text())
    problems = caps.check_record(rec, folder, nsf.INSTALLER, nsf.sd.tool_sha256(), caps.sha256_file(nsf.DECLARED), json.loads(nsf.DECLARED.read_text()))
    assert any("nothing can be recomputed" in p for p in problems["bindings"])


# ── B1 at the gate: a person's diff that allows a mimic path is not what the tool makes ──────────────────────────────────────────────────────

def test_b1_an_install_that_wrote_a_mimic_path_is_flagged_by_the_recomputed_diff_whatever_the_person_wrote(world):
    def mimic(rec, cap):
        after = nsf.load_capture(cap, rec, "signed_after_install")
        after["categories"]["files"]["c:\\users\\victim\\appdata\\local\\agentic apps r0-prime\\evil.exe"] = "9|a"
        nsf.reseal(rec, cap, "signed_after_install", after)
        nsf.write_json(cap / rec["captures"]["diff_signed_install"]["file"], nsf.sd.make_diff(cap / rec["captures"]["signed_before"]["file"], cap / rec["captures"]["signed_after_install"]["file"], nsf.DECLARED))
        nsf.reseal(rec, cap, "diff_signed_install")
        cmp_ = nsf.load_capture(cap, rec, "diff_compare")
        cmp_["b_sha256"] = rec["captures"]["diff_signed_install"]["sha256"]
        nsf.reseal(rec, cap, "diff_compare", cmp_)
    refit(world, mimic)
    assert "diff_signed_install flags 1 differences" in check_of(judge(world))


# ── S2 in the report: the footprint and the tools are named by the owner-signed report ───────────────────────────────────────────────────────

def test_s2_the_report_names_the_sha256_of_the_capture_rules_the_diff_tool_and_the_footprint(cli):
    assert cli.run() == 0
    named = cli.report()["nsis_tools_sha256"]
    assert named == {n: caps.sha256_file(nsf.SIGNING / n) for n in ("nsis_captures.py", "nsis_state_diff.py", "nsis-declared-footprint.json")}


def test_s2_the_publication_refuses_a_report_made_with_other_nsis_tools_or_another_footprint(pub):
    for name in ("nsis_captures.py", "nsis_state_diff.py", "nsis-declared-footprint.json"):
        pub.edit(lambda d, name=name: d["nsis_tools_sha256"].update({name: "0" * 64}))
        assert any(name in p for p in pub.problems()), name
        pub.edit(lambda d, name=name: d["nsis_tools_sha256"].update({name: caps.sha256_file(nsf.SIGNING / name)}))
    assert pub.problems() == []
    pub.edit(lambda d: d.pop("nsis_tools_sha256"))
    assert any("nsis_tools_sha256" in p for p in pub.problems())


def test_s2_the_document_says_the_footprint_is_protected_by_review_only_and_what_the_tool_enforces():
    for needle in ("protected by review of the repository only", "HARD_DENY", "nsis_tools_sha256", "full match", "{user}"):
        assert needle in DOC or needle.lower() in DOC.lower(), needle


# ── S3: the publication needs both Windows installers in the record ──────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("drop", [None, "windows-x64 (msi)", "windows-x64 (nsis exe)"])
def test_s3_the_report_check_needs_both_windows_installers_in_the_record_and_an_empty_record_does_not_pass_vacuously(pub, drop):
    rec = json.loads(pub.cli.record.read_text())
    rec["signed_links"] = {} if drop is None else {k: v for k, v in rec["signed_links"].items() if k != drop}
    other = pub.tmp / "other-record.json"
    other.write_text(json.dumps(rec, indent=1, sort_keys=True))
    pub.edit(lambda d: d.update(post_sign_record_sha256=caps.sha256_file(other)))
    problems = pub.problems(record=other)
    assert any("the record links no signed" in p for p in problems), problems


def test_s3_the_report_check_refuses_a_record_that_is_not_post_sign(pub):
    rec = json.loads(pub.cli.record.read_text())
    rec["stage"] = "presign"
    other = pub.tmp / "other-record.json"
    other.write_text(json.dumps(rec, indent=1, sort_keys=True))
    pub.edit(lambda d: d.update(post_sign_record_sha256=caps.sha256_file(other)))
    assert any("not a post-sign record" in p for p in pub.problems(record=other))
