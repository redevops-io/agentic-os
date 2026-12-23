"""The pre-sign qualification record (packaging/signing/presign_record.py): a signing or publication step refuses without a valid one. Every element of the record has a negative
control: remove or change it and `verify` must refuse. The record is made for real, by gate_retention at scope presign, from the same complete evidence tree the retention tests use,
in a throwaway git repository, and signed with a throwaway key."""
from __future__ import annotations

import copy
import functools
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if shutil.which("ssh-keygen") is None or shutil.which("git") is None:
    pytest.skip("ssh-keygen and git are needed", allow_module_level=True)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


T = load("test_gate_retention_for_presign", REPO / "tests" / "test_gate_retention.py")
PR = load("presign_record", REPO / "packaging" / "signing" / "presign_record.py")
gr = T.gr
#: the evidence of the fixture names the integrated journey's candidate snap (it is not a candidate variant): given as an owner gives it
_evaluate = functools.partial(gr.evaluate, journey_artifacts=T.JOURNEY_ARTIFACTS)
MAC = T.MAC


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def world(tmp_path):
    """A repository holding what the verifier reads, a complete evidence tree, a real presign record, and a throwaway signing key."""
    repo = tmp_path / "repo"
    (repo / "packaging" / "acceptance").mkdir(parents=True)
    for rel in ("packaging/acceptance/gate_retention.py", "packaging/acceptance/required_gates.json"):
        shutil.copy(REPO / rel, repo / rel)
    (repo / "packaging" / "projects_ui.lock.json").write_text(json.dumps({"sha256": "e" * 64, "source_commit": "1" * 40}))
    (repo / "packaging" / "requirements.lock").write_text("a==1\n")
    (repo / "uv.lock").write_text("lock\n")
    (repo / "packaging" / "toolchain.env").write_text("PYTHON_VERSION=3.12.10\n")
    git(repo, "init", "-q")
    git(repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "-A")
    git(repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "-m", "candidate")
    commit, tree = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")
    ev, manual = T.make_evidence(tmp_path)
    for vj in ev.rglob("variant.json"):                                   # the installers were built from the candidate commit
        d = json.loads(vj.read_text())
        if d.get("job") == "candidate":
            d["candidate_head_sha"] = commit
            vj.write_text(json.dumps(d))
    manifest = json.loads((repo / "packaging" / "acceptance" / "required_gates.json").read_text())
    report = _evaluate(manifest, "presign", ev, manual, [], T.ARTIFACTS, T.SIGNED)
    assert report["verdict"] == "QUALIFIED", report["blocking"][:5]
    record = gr.build_record(report, manifest, T.ARTIFACTS, str(repo), commit, tree, {"redevops-sidecar.exe": "a" * 64, "agentic-r0prime.exe": "b" * 64})
    key = tmp_path / "key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    fp = subprocess.run(["ssh-keygen", "-lf", str(key) + ".pub"], capture_output=True, text=True).stdout.split()[1]
    w = type("W", (), {})()
    w.tmp, w.repo, w.commit, w.tree, w.record, w.key, w.fp, w.manifest = tmp_path, repo, commit, tree, record, key, fp, manifest
    w.ev, w.manual = ev, manual
    return w


def write_signed(w, record, name="record.json", key=None):
    p = w.tmp / name
    p.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    sig = Path(str(p) + ".sig")
    if sig.exists():
        sig.unlink()
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key or w.key), "-n", PR.NAMESPACE, str(p)], check=True, capture_output=True)
    return p, sig


def verify(w, record=None, *, stage="presign", extra=(), sig_with=None, commit=None, tree=None, file_sig=None, pubkey=None, manifest=None):
    p, sig = write_signed(w, record if record is not None else w.record, key=sig_with)
    args = ["verify", "--record", str(p), "--sig", str(file_sig or sig), "--pubkey", str(pubkey or str(w.key) + ".pub"), "--fingerprint", w.fp, "--repo", str(w.repo),
            "--commit", commit or w.commit, "--tree", tree or w.tree, "--stage", stage]
    if manifest:
        args += ["--manifest", str(manifest)]
    args += list(extra)
    return PR.main(args)


GOOD_ART = ["--artifact", f"{MAC}={T.ARTIFACTS[MAC]}"]


def test_a_genuine_record_for_the_exact_bytes_is_accepted(world, capsys):
    assert verify(world, extra=GOOD_ART) == 0
    assert "verified (presign)" in capsys.readouterr().out
    assert verify(world, extra=["--artifact", f"windows-x64 (msi)={T.ARTIFACTS['windows-x64 (msi)']}", "--require-variant", "windows-x64 (msi)"]) == 0


def test_a_record_is_only_made_from_a_qualified_presign_report(world):
    manifest = world.manifest
    for scope, verdict in (("release", "QUALIFIED"), ("presign", "NOT QUALIFIED")):
        report = dict(_evaluate(manifest, "presign", world.ev, world.manual, [], T.ARTIFACTS, T.SIGNED), scope=scope, verdict=verdict)
        with pytest.raises(gr.Misconfigured):
            gr.build_record(report, manifest, T.ARTIFACTS, str(world.repo), world.commit, world.tree)
    with pytest.raises(gr.Misconfigured):
        gr.build_record(_evaluate(manifest, "presign", world.ev, world.manual, [], T.ARTIFACTS, T.SIGNED), manifest, T.ARTIFACTS, str(world.repo), world.commit, "0" * 40)


def test_a_record_made_from_the_windows_prebuild_manifest_names_its_payloads_as_the_qualified_inner_files(world, tmp_path):
    """2026-12-10: the record of candidate 3674c5b4 was made with --windows-manifest and came out with an EMPTY windows_inner (the dict literal wrote
    "windows_inner": {} after **win), so the x64 signing guard refused every payload. The payloads of the prebuild must be the record's windows_inner."""
    payloads = [{"role": "launcher-1", "name": "launcher-" + "1" * 64 + ".exe", "sha256": "1" * 64}, {"role": "launcher-2", "name": "launcher-" + "2" * 64 + ".exe", "sha256": "2" * 64},
                {"role": "sidecar", "name": "sidecar-" + "3" * 64 + ".exe", "sha256": "3" * 64}, {"role": "nsis-uninstaller", "name": "uninstaller-" + "4" * 64 + ".exe", "sha256": "4" * 64}]
    wm = {"arch": "x64", "source": {"commit": world.commit, "tree": world.tree}, "workflow": {"run_id": "123"}, "payloads": payloads,
          "installers": {"msi": {"sha256": T.ARTIFACTS["windows-x64 (msi)"]}, "nsis": {"sha256": T.ARTIFACTS["windows-x64 (nsis exe)"]}}}
    report = _evaluate(world.manifest, "presign", world.ev, world.manual, [], T.ARTIFACTS, T.SIGNED)
    rec = gr.build_record(report, world.manifest, T.ARTIFACTS, str(world.repo), world.commit, world.tree, windows_manifest=wm, windows_manifest_sha256="5" * 64)
    assert rec["windows_inner"] == {p["name"]: p["sha256"] for p in payloads}
    assert rec["windows_payloads"] == [{"role": p["role"], "sha256": p["sha256"]} for p in payloads]
    req = tmp_path / "REQUESTS.sha256"
    req.write_text("".join(f"{p['sha256']}  requests-inner/{p['name']}\n" for p in payloads))
    assert verify(world, rec, extra=["--inner", str(req)]) == 0


def mutate(world, change):
    rec = copy.deepcopy(world.record)
    change(rec)
    return rec


@pytest.mark.parametrize("name,change", [
    ("schema", lambda r: r.update(schema="redevops.presign-record/2")),
    ("not produced by gate_retention", lambda r: r["produced_by"].update(tool="a_hand_script.py")),
    ("not scope presign", lambda r: r["produced_by"].update(scope="qualification")),
    ("another gate_retention", lambda r: r["produced_by"].update(tool_sha256="0" * 64)),
    ("another manifest", lambda r: r["produced_by"].update(manifest_sha256="0" * 64)),
    ("not plain QUALIFIED", lambda r: r.update(verdict="QUALIFIED WITH LISTED EXCEPTIONS")),
    ("a blocking finding", lambda r: r.update(blocking=[{"gate": "x"}])),
    ("a listed exception", lambda r: r.update(excepted=[{"gate": "x"}])),
    ("another commit", lambda r: r["candidate"].update(commit="1" * 40)),
    ("another tree", lambda r: r["candidate"].update(tree="2" * 40)),
    ("another UI bundle", lambda r: r["candidate"].update(ui_asset_sha256="3" * 64)),
    ("another runtime lock", lambda r: r["candidate"].update(requirements_lock_sha256="4" * 64)),
    ("another uv lock", lambda r: r["candidate"].update(uv_lock_sha256="5" * 64)),
    ("another toolchain", lambda r: r["candidate"].update(toolchain_env_sha256="6" * 64)),
    ("a mandatory gate missing", lambda r: r.update(satisfied_gates=[g for g in r["satisfied_gates"] if g["gate"] != "independent-blackbox"])),
    ("a step missing", lambda r: r.update(satisfied_gates=[g for g in r["satisfied_gates"] if g["gate"] != "step download"])),
    ("an upgrade gate missing", lambda r: r.update(satisfied_gates=[g for g in r["satisfied_gates"] if not g["gate"].startswith("upgrade-with-approvals from r0prime-v0.1.10")])),
    ("a mandatory gate missing on one variant", lambda r: r.update(satisfied_gates=[g for g in r["satisfied_gates"] if not (g["gate"] == "hostile-extraction" and g["variant"] == MAC)])),
    ("the real-model class replaced by a simulator", lambda r: [g.update({"class": "simulator"}) for g in r["satisfied_gates"] if g["gate"] == "realmodel-pack"]),
    ("a manual step claimed as installed-test", lambda r: [g.update({"class": "installed-test"}) for g in r["satisfied_gates"] if g["gate"] == "macos-launcher-window-person"]),
    ("a UI override", lambda r: r["ui"][0].update(override=True)),
    ("an unknown UI override", lambda r: r["ui"][0].pop("override")),
    ("two UIs", lambda r: r["ui"][0].update(fingerprint="9" * 64)),
    ("a missing UI record", lambda r: r.update(ui=[])),
    ("no independent black-box result", lambda r: r["blackbox"].update(result_sha256=None)),
    ("black-box bound to another package", lambda r: r["blackbox"].update(package_sha256="7" * 64)),
    ("black-box on other installers", lambda r: r["blackbox"].update(artifacts={**r["blackbox"]["artifacts"], MAC: "8" * 64})),
    ("black-box result not among the evidence", lambda r: r["evidence_files"].pop("manual/independent-blackbox/result.json")),
    ("fewer than seven installers", lambda r: r["artifacts"].pop(MAC)),
    ("an installer without a sha256", lambda r: r["artifacts"].update({MAC: "not-a-hash"})),
    ("invalidated evidence among the files", lambda r: r["evidence_files"].update({"manual/realmodel-public/functional-gate.json": "76c69d5bc5dae463d199785fbe8e324b795a55541f55e3a75003b2be749c971e"})),
    ("another list of invalid evidence", lambda r: r["invalid_evidence"].update(listed=0)),
])
def test_every_missing_or_mismatched_element_makes_the_record_refused(world, name, change, capsys):
    assert verify(world, mutate(world, change), extra=GOOD_ART) == 1, name
    assert "REFUSED" in capsys.readouterr().err


def test_the_wrong_commit_or_tree_being_signed_is_refused(world, capsys):
    other = world.tmp / "other"
    assert verify(world, extra=GOOD_ART, commit="1" * 40) == 1
    assert verify(world, extra=GOOD_ART, tree="2" * 40) == 1


def test_a_rebuilt_installer_is_not_the_qualified_one(world, capsys):
    assert verify(world, extra=["--artifact", f"{MAC}={hashlib.sha256(b'a rebuild of the same commit').hexdigest()}"]) == 1
    assert "is not the one the record names" in capsys.readouterr().err


def test_nothing_named_to_sign_is_refused_and_so_is_a_variant_that_was_not_named(world, capsys):
    assert verify(world) == 1
    assert "no artifact was named" in capsys.readouterr().err
    assert verify(world, extra=GOOD_ART + ["--require-variant", "windows-x64 (msi)"]) == 1


def test_a_file_is_hashed_by_the_verifier_itself(world):
    good = world.tmp / "dmg"
    good.write_bytes(b"x")
    rec = mutate(world, lambda r: (r["artifacts"].update({MAC: hashlib.sha256(b"x").hexdigest()}), r["blackbox"].update(artifacts=r["artifacts"])))
    # the package digest binds the installer hashes, so a record naming other bytes needs its black-box result remade: refused until it is
    assert verify(world, rec, extra=["--file", f"{MAC}={good}"]) == 1
    assert verify(world, extra=["--file", f"{MAC}={world.tmp / 'missing'}"]) == 1


def test_an_unsigned_altered_or_wrongly_signed_record_is_refused(world, capsys):
    p, sig = write_signed(world, world.record)
    args = ["verify", "--record", str(p), "--sig", str(sig), "--pubkey", str(world.key) + ".pub", "--fingerprint", world.fp, "--repo", str(world.repo), "--commit", world.commit,
            "--tree", world.tree, "--stage", "presign", *GOOD_ART]
    assert PR.main(args) == 0
    p.write_text(p.read_text().replace(world.commit, "f" * 40))                          # altered after signing
    assert PR.main(args) == 1
    sig.unlink()                                                                         # no signature
    assert PR.main(args) == 1
    assert "not a file" in capsys.readouterr().err
    other = world.tmp / "otherkey"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True)
    assert verify(world, extra=GOOD_ART, sig_with=other) == 1                            # signed by a key that is not the release key
    assert verify(world, extra=GOOD_ART, pubkey=str(other) + ".pub") == 1                # the public key is not the release key


def test_a_record_signed_for_another_purpose_is_refused(world):
    p = world.tmp / "wrongns.json"
    p.write_text(json.dumps(world.record, indent=1, sort_keys=True) + "\n")
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(world.key), "-n", "redevops-qa-release@v1", str(p)], check=True, capture_output=True)    # the manifest's namespace
    assert verify(world, extra=GOOD_ART, file_sig=str(p) + ".sig") == 1


def test_a_gate_list_that_shrank_cannot_be_hidden_in_the_record(world):
    smaller = copy.deepcopy(world.manifest)
    smaller["candidate_gates"] = [g for g in smaller["candidate_gates"] if g["id"] != "hostile-extraction"]
    path = world.tmp / "smaller.json"
    path.write_text(json.dumps(smaller))
    # the record was made against the real list; checking it against a list with another digest is refused as another manifest
    assert verify(world, extra=GOOD_ART, manifest=path) == 1


def test_unsigned_inner_files_must_be_those_of_the_qualified_installers(world, capsys):
    ok = world.tmp / "requests_ok.sha256"
    ok.write_text(f"{'a' * 64}  requests-inner/redevops-sidecar.exe\n{'b' * 64}  requests-inner/agentic-r0prime.exe\n")
    assert verify(world, extra=GOOD_ART + ["--inner", str(ok)]) == 0
    rebuilt = world.tmp / "requests_rebuilt.sha256"
    rebuilt.write_text(f"{'c' * 64}  requests-inner/redevops-sidecar.exe\n")
    assert verify(world, extra=GOOD_ART + ["--inner", str(rebuilt)]) == 1
    assert "not one of the qualified installer's inner files" in capsys.readouterr().err
    nothing = world.tmp / "empty.sha256"
    nothing.write_text("\n")
    assert verify(world, extra=GOOD_ART + ["--inner", str(nothing)]) == 1
    bare = mutate(world, lambda r: r.update(windows_inner={}))
    assert verify(world, bare, extra=GOOD_ART + ["--inner", str(ok)]) == 1


def test_publication_needs_the_post_sign_record_that_links_signed_files_to_the_qualified_ones(world, capsys):
    signed = {v: hashlib.sha256(("signed " + v).encode()).hexdigest() for v in T.ARTIFACTS}
    links = {v: {"unsigned_sha256": T.ARTIFACTS[v], "signed_sha256": signed[v]} for v in ("windows-x64 (msi)", "windows-x64 (nsis exe)")}
    lf, pre = world.tmp / "links.json", world.tmp / "pre.json"
    lf.write_text(json.dumps(links))
    pre.write_text(json.dumps(world.record, indent=1, sort_keys=True) + "\n")
    out = world.tmp / "post.json"
    assert PR.main(["link", "--record", str(pre), "--links", str(lf), "--out", str(out)]) == 0
    post = json.loads(out.read_text())
    ok = ["--artifact", f"windows-x64 (msi)={signed['windows-x64 (msi)']}"]
    assert verify(world, post, stage="postsign", extra=ok) == 0
    assert verify(world, post, stage="postsign", extra=["--artifact", f"windows-x64 (msi)={T.ARTIFACTS['windows-x64 (msi)']}"]) == 1       # the unsigned file is not the published one
    assert verify(world, world.record, stage="postsign", extra=ok) == 1                                                                # a pre-sign record is not a post-sign one
    assert verify(world, post, stage="presign", extra=ok) == 1                                                                         # nor the other way round
    bad_links = dict(links, **{"windows-x64 (msi)": {"unsigned_sha256": hashlib.sha256(b"a rebuild").hexdigest(), "signed_sha256": signed["windows-x64 (msi)"]}})
    lf.write_text(json.dumps(bad_links))
    assert PR.main(["link", "--record", str(pre), "--links", str(lf), "--out", str(out)]) == 1
    assert "does not start from the qualified installer" in capsys.readouterr().err
    forged = dict(post, signed_links=bad_links)
    assert verify(world, forged, stage="postsign", extra=ok) == 1


def test_the_command_line_of_gate_retention_writes_the_record_only_when_qualified(world, tmp_path):
    frozen = world.tmp / "frozen.json"
    frozen.write_text(json.dumps(T.ARTIFACTS))
    signed = world.tmp / "signed.json"
    signed.write_text(json.dumps(T.SIGNED))
    snap = world.tmp / "journey.json"
    snap.write_text(json.dumps(T.JOURNEY_ARTIFACTS))
    out = world.tmp / "made.json"
    base = ["--scope", "presign", "--evidence", str(world.ev), "--manual", str(world.manual), "--manifest", str(world.repo / "packaging/acceptance/required_gates.json"),
            "--artifacts", str(frozen), "--journey-artifacts", str(snap), "--record-out", str(out), "--repo", str(world.repo), "--candidate-commit", world.commit, "--candidate-tree", world.tree]
    assert gr.main(base) == 0 and json.loads(out.read_text())["candidate"]["commit"] == world.commit
    out.unlink()
    (world.manual / "independent-blackbox" / "result.json").unlink()
    assert gr.main(base) == 1 and not out.exists()


# ── the enforcement points: removing one is a visible change of a test ───────────────────────────────────────────────────────────────────────────
WF = REPO / ".github" / "workflows"


def job_text(name, job):
    import re as _re
    text = (WF / name).read_text(encoding="utf-8")
    start = text.index(f"\n  {job}:\n")
    nxt = _re.search(r"\n  [a-z][a-z0-9-]*:\n", text[start + 1:])
    return text[start:start + 1 + nxt.start()] if nxt else text[start:]


@pytest.mark.parametrize("workflow,key", [("windows-signing-r0prime.yml", "windows_inner"), ("windows-signing-r0prime-arm64.yml", "windows_arm64_inner")])
def test_both_windows_signing_workflows_verify_the_record_before_anything_is_signed(workflow, key):
    guard = job_text(workflow, "guard")
    assert "presign_record.py verify" in guard and "--stage presign --record-only" in guard and "release-signing-key.pub" in guard
    inner = job_text(workflow, "sign-inner")
    assert inner.index("--inner round1-dl/round1/REQUESTS.sha256") < inner.index("azure/login") and f"--inner-key {key}" in inner and "--stage presign" in inner
    assert "path: dispatch" in inner                                   # the tooling and the record come from the dispatched ref, the build commit predates them
    container = job_text(workflow, "sign-container")
    assert container.index("presign_record.py verify") < container.index("azure/login") and "--record-only" in container
    for job in ("guard", "sign-inner", "sign-container"):
        text = job_text(workflow, job)
        assert "continue-on-error" not in text and "|| true" not in text.split("presign_record.py")[1].split("\n")[0]


def test_release_publish_verifies_the_post_sign_record_for_the_files_it_uploads():
    text = (WF / "release-publish.yml").read_text(encoding="utf-8")
    at = text.index("presign_record.py verify")
    assert at < text.index("gh release create") and "--stage postsign" in text[at:at + 900]
    assert '--file "windows-x64 (msi)=' in text and '--file "windows-x64 (nsis exe)=' in text and text.count("--require-variant") == 2


def test_the_signing_scripts_and_workflows_name_the_same_record_and_key():
    for name, rec in (("windows-signing-r0prime.yml", "presign-record.json"), ("windows-signing-r0prime-arm64.yml", "presign-record-arm64.json")):
        assert f"packaging/signing/presign/{rec}" in (WF / name).read_text(encoding="utf-8")
    assert "packaging/signing/presign/postsign-record.json" in (WF / "release-publish.yml").read_text(encoding="utf-8")
    assert PR.RELEASE_KEY_FINGERPRINT in subprocess.run(["ssh-keygen", "-lf", str(REPO / "packaging" / "signing" / "release-signing-key.pub")], capture_output=True, text=True).stdout


def test_a_record_for_the_arm64_installers_does_not_exist_until_they_are_qualified(world, tmp_path):
    ok = world.tmp / "arm.sha256"
    ok.write_text(f"{'a' * 64}  requests-inner/redevops-sidecar.exe\n")
    assert verify(world, extra=["--inner", str(ok), "--inner-key", "windows_arm64_inner", "--record-only"]) == 1          # no qualified arm64 inner files: signing refuses


def test_the_owners_signing_command_signs_a_record_with_a_throwaway_key_end_to_end(world):
    """The dry run the owner is shown: the script, a throwaway key, a real record. The same flow with the release key differs only in where the key comes from."""
    script = REPO / "packaging" / "signing" / "presign" / "sign_presign_record.sh"
    rec = world.tmp / "to-sign.json"
    rec.write_text(json.dumps(world.record, indent=1, sort_keys=True) + "\n")
    digest = hashlib.sha256(rec.read_bytes()).hexdigest()
    base = ["bash", str(script), "--record", str(rec), "--private-key", str(world.key), "--pubkey", str(world.key) + ".pub", "--fingerprint", world.fp, "--repo", str(world.repo)]
    p = subprocess.run(base + ["--confirm-sha256", digest], capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "DRY RUN WITH A THROWAWAY KEY" in p.stdout and "SIGNED OK" in p.stdout and (world.tmp / "to-sign.json.sig").is_file()
    # the verifier that a signing step runs accepts that signature, and refuses the same record once it is edited
    args = ["verify", "--record", str(rec), "--sig", str(rec) + ".sig", "--pubkey", str(world.key) + ".pub", "--fingerprint", world.fp, "--repo", str(world.repo),
            "--commit", world.commit, "--tree", world.tree, "--stage", "presign", *GOOD_ART]
    assert PR.main(args) == 0
    rec.write_text(rec.read_text().replace(world.commit, "e" * 40))
    assert PR.main(args) == 1
    # nothing is signed when the typed digest is not the record's, and the real fingerprint is not accepted for a throwaway key
    rec.write_text(json.dumps(world.record, indent=1, sort_keys=True) + "\n")
    (world.tmp / "to-sign.json.sig").unlink()
    bad = subprocess.run(base + ["--confirm-sha256", "0" * 64], capture_output=True, text=True, timeout=120)
    assert bad.returncode != 0 and "nothing was signed" in bad.stderr and not (world.tmp / "to-sign.json.sig").exists()
    real = subprocess.run(["bash", str(script), "--record", str(rec), "--confirm-sha256", digest, "--private-key", str(world.key), "--pubkey", str(world.key) + ".pub", "--repo", str(world.repo)],
                          capture_output=True, text=True, timeout=120)
    assert real.returncode != 0 and "needs --fingerprint" in real.stderr


# ── the Windows additions: the arm64 Store-track record, the signing link, the release manifest ────────────────────────────────
def arm64_record(world):
    gr_ = world.record["candidate"]
    return {"schema": "redevops.presign-record-arm64/2", "stage": "presign", "candidate": {"commit": world.commit, "tree": world.tree, **{k: v for k, v in gr_.items() if k.endswith("_sha256")}},
            "artifacts": {"windows-arm64 (msi)": "a" * 64, "windows-arm64 (nsis exe)": "b" * 64}, "windows_arm64_inner": {"sidecar.exe": "c" * 64, "launcher.exe": "d" * 64},
            "windows_arm64_payloads": [{"role": "sidecar", "sha256": "c" * 64}], "windows_arm64_prebuild": {"run_id": "5", "manifest_sha256": "e" * 64},
            "presign_checks": {"manifest_sha256": "e" * 64, "results": [{"check": n, "status": "pass"} for n in PR.ARM64_PRESIGN]}}


def test_the_arm64_pre_sign_rows_are_the_ones_checkable_on_unsigned_bytes_and_the_rest_stay_post_sign():
    # the pre-sign record cannot carry rows that need the signed files (the signing run makes those itself): that was a circle no run could pass
    assert set(PR.ARM64_PRESIGN) < set(PR.ARM64_STORE_TRACK)
    assert not any("Authenticode" in n or "signed" in n or "installed" in n for n in PR.ARM64_PRESIGN)
    assert {n for n in PR.ARM64_STORE_TRACK if "Authenticode" in n or "signed" in n or "installed" in n} == set(PR.ARM64_STORE_TRACK) - set(PR.ARM64_PRESIGN)


def arm_verify(world, rec, extra=()):
    return verify(world, rec, extra=["--kind", "arm64", *extra])


def test_the_arm64_record_is_separate_from_the_seven_variant_one_and_needs_its_own_pre_sign_checks(world, capsys):
    rec = arm64_record(world)
    assert arm_verify(world, rec, ["--record-only"]) == 0
    assert arm_verify(world, rec, ["--artifact", "windows-arm64 (msi)=" + "a" * 64]) == 0
    for name, change in (("a seven-variant record offered as arm64", lambda r: r.update(schema="redevops.presign-record/1")),
                         ("the old record shape, with post-sign rows", lambda r: r.update(schema="redevops.presign-record-arm64/1")),
                         ("a pre-sign check missing", lambda r: r["presign_checks"]["results"].pop()),
                         ("a pre-sign check failed", lambda r: r["presign_checks"]["results"][0].update(status="fail")),
                         ("an extra row", lambda r: r["presign_checks"]["results"].append({"check": PR.ARM64_STORE_TRACK[0], "status": "pass"})),
                         ("checks of another prebuild", lambda r: r["presign_checks"].update(manifest_sha256="9" * 64)),
                         ("no pre-sign checks", lambda r: r.pop("presign_checks")),
                         ("another commit", lambda r: r["candidate"].update(commit="1" * 40)),
                         ("a seven-variant installer in it", lambda r: r["artifacts"].update({MAC: "f" * 64})),
                         ("an installer without a sha256", lambda r: r["artifacts"].update({"windows-arm64 (msi)": "x"})),
                         ("no arm64 payloads", lambda r: r.update(windows_arm64_payloads=[]))):
        bad = copy.deepcopy(rec)
        change(bad)
        assert arm_verify(world, bad, ["--record-only"]) == 1, name
    assert arm_verify(world, rec, ["--artifact", "windows-arm64 (msi)=" + "9" * 64]) == 1                                        # another build
    ok = world.tmp / "inner_ok.sha256"
    ok.write_text(f"{'c' * 64}  requests-inner/redevops-sidecar.exe\n")
    assert arm_verify(world, rec, ["--inner", str(ok)]) == 0
    ok.write_text(f"{'0' * 64}  requests-inner/redevops-sidecar.exe\n")
    assert arm_verify(world, rec, ["--inner", str(ok)]) == 1
    # and the seven-variant verifier does not accept an arm64 record
    assert verify(world, rec, extra=["--record-only"]) == 1


def test_make_arm64_takes_the_pre_sign_checks_of_the_unsigned_prebuild_and_the_guard_accepts_the_record(world, capsys):
    """The arm64 signing guard verifies this record before anything is signed: make-arm64 must produce a record that passes it from pre-sign evidence alone."""
    man = world.tmp / "arm64-manifest.json"
    man.write_text(json.dumps({"schema": "redevops.windows-prebuild/1", "arch": "arm64", "source": {"commit": world.commit, "tree": world.tree},
                               "installers": {"msi": {"name": "a.msi", "sha256": "a" * 64, "size": 1}, "nsis": {"name": "a-setup.exe", "sha256": "b" * 64, "size": 1}},
                               "payloads": [{"role": "sidecar", "name": "sidecar.exe", "sha256": "c" * 64}], "workflow": {"run_id": "5"}}))
    checks = world.tmp / "checks.json"

    def make(rows, manifest_sha=None):
        checks.write_text(json.dumps({"arch": "arm64", "stage": "presign", "manifest_sha256": manifest_sha or PR.sha256_file(str(man)), "msi_template": "Arm64;0",
                                      "pe_machines": {"sidecar": "0xaa64"}, "results": rows}))
        out = world.tmp / "rec-arm64.json"
        rc = PR.main(["make-arm64", "--manifest", str(man), "--presign-checks", str(checks), "--repo", str(world.repo), "--commit", world.commit, "--tree", world.tree, "--out", str(out)])
        return rc, (json.loads(out.read_text()) if rc == 0 else None)

    good = [{"check": n, "status": "pass"} for n in PR.ARM64_PRESIGN]
    rc, rec = make(good)
    assert rc == 0 and rec["schema"] == "redevops.presign-record-arm64/2" and "store_track" not in rec
    assert rec["presign_checks"]["sha256"] == PR.sha256_file(str(checks))
    assert arm_verify(world, rec, ["--record-only"]) == 0
    for name, rows, msha in (("a failed row", [dict(good[0], status="fail"), good[1]], None), ("a missing row", good[:1], None),
                             ("a post-sign row offered at pre-sign", good + [{"check": PR.ARM64_STORE_TRACK[0], "status": "pass"}], None),
                             ("checks of another prebuild", good, "9" * 64)):
        assert make(rows, msha)[0] == 1, name
    capsys.readouterr()


def windows_link(world, manifest_sha="m" * 64):
    return {"schema": "redevops.windows-signing-link/1", "arch": "x64", "prebuild_manifest_sha256": manifest_sha, "source": {"commit": world.commit, "tree": world.tree},
            "payloads": [{"role": "launcher", "unsigned_sha256": "1" * 64, "signed_sha256": "2" * 64}, {"role": "sidecar", "unsigned_sha256": "3" * 64, "signed_sha256": "4" * 64}],
            "installers": {"msi": {"unsigned_sha256": T.ARTIFACTS["windows-x64 (msi)"], "signed_sha256": "5" * 64}, "nsis": {"unsigned_sha256": T.ARTIFACTS["windows-x64 (nsis exe)"], "signed_sha256": "6" * 64}}}


def windows_pre(world):
    rec = copy.deepcopy(world.record)
    rec["windows_payloads"] = [{"role": "launcher", "sha256": "1" * 64}, {"role": "sidecar", "sha256": "3" * 64}]
    rec["windows_prebuild"] = {"run_id": "7", "manifest_sha256": "m" * 64}
    return rec


def good_results(world, tmp_name="x"):
    import windows_prebuild_manifest as wpm_
    rp = world.tmp / f"{tmp_name}-results.json"
    rp.write_text(json.dumps({"arch": "x64", "results": [{"name": n, "status": "PASS"} for n in wpm_.POST_SIGN_ROWS], "problems": []}))
    return rp


def make_link(world, rec, link, tmp_name="x", results=None):
    pre, lf, out = world.tmp / f"{tmp_name}-pre.json", world.tmp / f"{tmp_name}-link.json", world.tmp / f"{tmp_name}-post.json"
    pre.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")
    lf.write_text(json.dumps(link))
    rp = results or good_results(world, tmp_name)
    rc = PR.main(["link", "--record", str(pre), "--windows-link", str(lf), "--windows-results", str(rp), "--out", str(out)])
    return rc, out, lf


def test_the_post_sign_record_takes_the_windows_links_from_the_signing_link_and_names_its_hash(world):
    rc, out, lf = make_link(world, windows_pre(world), windows_link(world))
    assert rc == 0
    post = json.loads(out.read_text())
    assert post["stage"] == "postsign" and post["windows_signing_link_sha256"] == PR.sha256_file(str(lf))
    assert post["signed_links"]["windows-x64 (msi)"] == {"unsigned_sha256": T.ARTIFACTS["windows-x64 (msi)"], "signed_sha256": "5" * 64}
    assert verify(world, post, stage="postsign", extra=["--artifact", "windows-x64 (nsis exe)=" + "6" * 64]) == 0
    assert verify(world, post, stage="postsign", extra=["--artifact", "windows-x64 (nsis exe)=" + T.ARTIFACTS["windows-x64 (nsis exe)"]]) == 1


@pytest.mark.parametrize("name,change", [
    ("another prebuild manifest", lambda l: l.update(prebuild_manifest_sha256="0" * 64)),
    ("another commit", lambda l: l["source"].update(commit="9" * 40)),
    ("unsigned payloads that are not the record's", lambda l: l["payloads"][0].update(unsigned_sha256="0" * 64)),
    ("a payload missing", lambda l: l["payloads"].pop()),
    ("an arm64 link", lambda l: l.update(arch="arm64")),
    ("another schema", lambda l: l.update(schema="redevops.windows-signing-link/2")),
])
def test_a_signing_link_that_is_not_of_this_record_is_refused(world, name, change, capsys):
    link = windows_link(world)
    change(link)
    assert make_link(world, windows_pre(world), link, "bad")[0] == 1, name


def test_the_final_release_manifest_must_name_the_signed_windows_installers_and_no_arm64_file(world, tmp_path):
    rc, out, _ = make_link(world, windows_pre(world), windows_link(world))
    man = {"platforms": {"macos": [{"name": "Agentic.Apps.R0-prime_0.1.9_aarch64.dmg", "sha256": "7" * 64}], "windows-x64": [{"name": "Agentic.Apps.R0-prime_0.1.9_x64_en-US.msi", "sha256": "5" * 64},
                                                                                                              {"name": "Agentic.Apps.R0-prime_0.1.9_x64-setup.exe", "sha256": "6" * 64}]}}
    mp = tmp_path / "man.json"
    mp.write_text(json.dumps(man))
    check = lambda: PR.main(["manifest-check", "--manifest", str(mp), "--record", str(out)])      # noqa: E731
    assert check() == 0
    good = json.loads(json.dumps(man))
    man["platforms"]["windows-x64"][0]["sha256"] = T.ARTIFACTS["windows-x64 (msi)"]                  # the UNSIGNED installer in the manifest
    mp.write_text(json.dumps(man))
    assert check() == 1
    man = json.loads(json.dumps(good))
    man["platforms"]["windows-x64"].pop()                                                             # one missing
    mp.write_text(json.dumps(man))
    assert check() == 1
    man = json.loads(json.dumps(good))
    man["platforms"]["windows-arm64"] = [{"name": "Agentic.Apps.R0-prime_0.1.9_arm64_en-US.msi", "sha256": "8" * 64}]
    mp.write_text(json.dumps(man))
    assert check() == 1
    mp.write_text(json.dumps(good))
    assert check() == 0


def test_the_publication_check_ties_the_signing_link_and_the_post_sign_results_to_the_record(world, tmp_path):
    import windows_prebuild_manifest as wpm_
    rc, out, lf = make_link(world, windows_pre(world), windows_link(world))
    res = world.tmp / "x-results.json"                                                                  # the file the record was made with
    args = lambda: ["windows-link-check", "--record", str(out), "--link", str(lf), "--results", str(res)]      # noqa: E731
    assert PR.main(args()) == 0
    good = res.read_text()
    res.write_text(json.dumps({"arch": "x64", "results": [{"name": n, "status": "FAIL"} for n in wpm_.POST_SIGN_ROWS], "problems": ["x"]}))
    assert PR.main(args()) == 1
    res.write_text(good)
    other = json.loads(lf.read_text())
    other["installers"]["msi"]["signed_sha256"] = "9" * 64
    lf.write_text(json.dumps(other))
    assert PR.main(args()) == 1                                                                         # a link other than the one the record names


def test_results_other_than_the_ones_the_record_was_made_with_are_refused_even_when_every_row_passes(world, capsys):
    """Found in review: only 'every row PASS' was checked, so a hand-written results file with one passing row could stand for the post-signing qualification."""
    import windows_prebuild_manifest as wpm_
    rc, out, lf = make_link(world, windows_pre(world), windows_link(world))
    res = world.tmp / "x-results.json"
    args = ["windows-link-check", "--record", str(out), "--link", str(lf), "--results", str(res)]
    assert PR.main(args) == 0
    res.write_text(json.dumps({"results": [{"name": "a", "status": "PASS"}], "problems": []}))                          # a different file: not the record's hash
    assert PR.main(args) == 1 and "windows_post_sign_results_sha256" in capsys.readouterr().err
    short = world.tmp / "short.json"
    short.write_text(json.dumps({"results": [{"name": n, "status": "PASS"} for n in wpm_.POST_SIGN_ROWS[:2]], "problems": []}))
    assert make_link(world, windows_pre(world), windows_link(world), "short", results=short)[0] == 1                      # the record is not made from partial results
    failing = world.tmp / "failing.json"
    failing.write_text(json.dumps({"results": [{"name": n, "status": "PASS"} for n in wpm_.POST_SIGN_ROWS], "problems": ["a problem"]}))
    assert make_link(world, windows_pre(world), windows_link(world), "failing", results=failing)[0] == 1
    rc2 = PR.main(["link", "--record", str(world.tmp / "x-pre.json"), "--windows-link", str(lf), "--out", str(world.tmp / "nope.json")])
    assert rc2 == 1 and "--windows-results" in capsys.readouterr().err


# ── per-group records: a platform group is qualified and signed on its own ───────────────────────────────────────────────────────────
LINUX = ["linux-deb", "linux-appimage"]
LINUX_VARIANTS = ["linux-amd64 (deb)", "linux-arm64 (deb)", "linux-amd64 (AppImage)", "linux-arm64 (AppImage)"]


def group_record(world, groups=LINUX, host=None, drop_gate=None):
    arts = {v: T.ARTIFACTS[v] for v in gr.select_groups(world.manifest, groups)["variants"]}
    manual = world.manual
    if drop_gate:
        manual = world.tmp / "manual-less"
        if not manual.exists():
            shutil.copytree(world.manual, manual)
            shutil.rmtree(manual / drop_gate)
    report = _evaluate(world.manifest, "presign", world.ev, manual, [], arts, {v: T.SIGNED[v] for v in arts}, world.commit, groups=groups,
                       host_artifacts={MAC: T.ARTIFACTS[MAC]} if host is None else host, blackbox_artifacts=T.ARTIFACTS)
    return report, arts


def test_a_linux_group_record_is_made_and_verified_without_the_dmg_or_the_windows_installers(world, capsys):
    report, arts = group_record(world)
    assert report["verdict"] == "QUALIFIED", report["blocking"][:5]
    assert report["groups"] == sorted(LINUX) and "windows-nsis-script-person" in report["not_in_these_groups"]
    rec = gr.build_record(report, world.manifest, arts, str(world.repo), world.commit, world.tree)
    assert rec["schema"] == PR.GROUP_SCHEMA and rec["groups"] == sorted(LINUX) and sorted(rec["artifacts"]) == sorted(LINUX_VARIANTS)
    assert rec["host_artifacts"] == {MAC: T.ARTIFACTS[MAC]} and rec["blackbox"]["artifacts"] == dict(sorted(T.ARTIFACTS.items()))
    deb = "linux-amd64 (deb)"
    ok = ["--group", "linux-deb", "--artifact", f"{deb}={T.ARTIFACTS[deb]}", "--require-variant", deb]
    assert verify(world, rec, extra=ok) == 0
    assert verify(world, rec, extra=["--group", "windows", "--artifact", f"{deb}={T.ARTIFACTS[deb]}"]) == 1          # it does not qualify the Windows group
    assert "does not qualify the group windows" in capsys.readouterr().err
    assert verify(world, rec, extra=["--artifact", f"windows-x64 (msi)={T.ARTIFACTS['windows-x64 (msi)']}"]) == 1   # nor a Windows installer
    assert verify(world, extra=ok) == 0                                                         # a record of every variant still qualifies every group


@pytest.mark.parametrize("name,change,text", [
    ("a gate the group needs is gone", lambda r: r.update(satisfied_gates=[g for g in r["satisfied_gates"] if g["gate"] != "integrated-journey-linux-deb"]), "integrated-journey-linux-deb"),
    ("a product-wide gate is gone", lambda r: r.update(satisfied_gates=[g for g in r["satisfied_gates"] if g["gate"] != "realmodel-pack"]), "realmodel-pack"),
    ("another group's installers", lambda r: r["artifacts"].update({"windows-x64 (msi)": "1" * 64}), "installers"),
    ("a group the list does not have", lambda r: r.update(groups=["linux-rpm"]), "groups"),
    ("no host installer for the product-wide gates", lambda r: r.update(host_artifacts={}), "host_artifacts"),
    ("a black-box package without this installer", lambda r: r["blackbox"]["artifacts"].update({"linux-amd64 (deb)": "2" * 64}), "black-box"),
    ("the group schema without groups", lambda r: r.pop("groups"), "groups"),
    ("a host installer of another commit", lambda r: r["host_bindings"][MAC].update(candidate_head_sha="f" * 40), "host_bindings"),
    ("a host installer without its binding", lambda r: r.pop("host_bindings"), "host_bindings"),
])
def test_a_group_record_that_lost_an_element_is_refused(world, name, change, text, capsys):
    report, arts = group_record(world)
    rec = gr.build_record(report, world.manifest, arts, str(world.repo), world.commit, world.tree)
    change(rec)
    deb = "linux-amd64 (deb)"
    assert verify(world, rec, extra=["--artifact", f"{deb}={T.ARTIFACTS[deb]}"]) == 1, name
    assert text in capsys.readouterr().err, name


def test_a_group_run_still_requires_every_gate_of_its_variants_and_the_product_wide_ones(world):
    report, _ = group_record(world, drop_gate="integrated-journey-linux-deb")
    assert report["verdict"] == "NOT QUALIFIED" and any(b["gate"] == "integrated-journey-linux-deb" for b in report["blocking"])
    report, _ = group_record(world, host={})                                                   # the real-model gates ran on the dmg: which one must be said
    assert report["verdict"] == "NOT QUALIFIED" and any(b["gate"].startswith("realmodel") for b in report["blocking"])
    with pytest.raises(gr.Misconfigured):
        gr.evaluate(world.manifest, "presign", world.ev, world.manual, [], T.ARTIFACTS, T.SIGNED, groups=["linux-deb"], only_variants=["linux-amd64 (deb)"])
    with pytest.raises(gr.Misconfigured):
        gr.select_groups(world.manifest, ["snap"])


def test_a_linux_group_is_released_on_its_own_chain_and_the_report_of_another_group_is_refused(world, tmp_path):
    """presign group record -> post-sign record (a Linux package is not signed: the link is to the bytes published) -> release-scope report on that record, all of
    the group alone; the publication's gate-report-check accepts it with no Windows link and refuses a report of other groups."""
    report, arts = group_record(world)
    pre = gr.build_record(report, world.manifest, arts, str(world.repo), world.commit, world.tree)
    signed = {v: T.SIGNED[v] for v in arts}
    lf, prep = tmp_path / "links.json", tmp_path / "pre.json"
    lf.write_text(json.dumps({v: {"unsigned_sha256": arts[v], "signed_sha256": signed[v]} for v in arts}))
    prep.write_text(json.dumps(pre, indent=1, sort_keys=True) + "\n")
    postp = tmp_path / "post.json"
    assert PR.main(["link", "--record", str(prep), "--links", str(lf), "--out", str(postp)]) == 0
    post = json.loads(postp.read_text())
    assert post["groups"] == sorted(LINUX) and post["schema"] == PR.GROUP_SCHEMA
    recp, recsig = write_signed(world, post, name="postsign-linux.json")
    rel = _evaluate(world.manifest, "release", world.ev, world.manual, [], arts, signed, world.commit, None, hashlib.sha256(recp.read_bytes()).hexdigest(), post, True,
                    groups=LINUX, host_artifacts={MAC: T.ARTIFACTS[MAC]}, blackbox_artifacts=T.ARTIFACTS)
    units = {(g["gate"], g["variant"]) for g in rel["satisfied_gates"]}
    assert ("appimage-window-close-person-amd64", "linux-amd64 (AppImage)") in units and not any(v.startswith("windows") or v == MAC for _, v in units if _ .startswith("step "))
    rel_blocking = [b for b in rel["blocking"]]
    repp = tmp_path / "release-gate-report.json"

    def check(rep):
        repp.write_text(json.dumps(rep, indent=1) + "\n")
        sig = Path(str(repp) + ".sig")
        if sig.exists():
            sig.unlink()
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(world.key), "-n", PR.REPORT_NAMESPACE, str(repp)], check=True, capture_output=True)
        return PR.gate_report_problems(str(repp), str(sig), str(world.key) + ".pub", world.fp, str(recp), str(world.repo), world.commit, [])

    (world.repo / "packaging" / "signing").mkdir(parents=True, exist_ok=True)
    for name in ("nsis_captures.py", "nsis_state_diff.py", "nsis-declared-footprint.json"):          # the tools the report names, as the checkout has them
        shutil.copy(REPO / "packaging" / "signing" / name, world.repo / "packaging" / "signing" / name)
    assert rel["verdict"] == "QUALIFIED" and rel_blocking == []
    assert check(rel) == []
    assert any("groups" in p for p in check(dict(rel, groups=["windows"])))
    assert any("release-scope unit not satisfied" in p for p in check(dict(rel, satisfied_gates=[g for g in rel["satisfied_gates"] if not g["gate"].startswith("appimage-window-close")])))


def test_a_product_wide_gate_on_an_installer_of_another_commit_does_not_qualify_a_group(world):
    """The real-model packs ran on the dmg: that dmg counts for the Linux groups only if it is of THIS build (its candidate job ran on it, built from this commit, in
    this candidate run). A dmg of another commit, or another dmg than the candidate job's, refuses the group record."""
    report, _ = group_record(world)
    assert report["verdict"] == "QUALIFIED" and report["host_bindings"][MAC]["candidate_head_sha"] == world.commit
    vj = next(p for p in world.ev.rglob("variant.json") if json.loads(p.read_text()).get("variant") == MAC and json.loads(p.read_text()).get("job") == "candidate")
    saved = vj.read_text()
    vj.write_text(json.dumps(dict(json.loads(saved), candidate_head_sha="f" * 40)))                  # the dmg was built from another commit
    report, _ = group_record(world)
    assert report["verdict"] == "NOT QUALIFIED" and any(b["gate"] == "host installer" and b["check"] == "candidate_head_sha" for b in report["blocking"])
    vj.write_text(saved)
    report, _ = group_record(world, host={MAC: "9" * 64})                                             # another dmg than this build's
    assert report["verdict"] == "NOT QUALIFIED" and any(b["gate"] == "host installer" and b["check"] == "installer_sha256" for b in report["blocking"])
    vj.write_text(json.dumps(dict(json.loads(saved), candidate_run_id="2")))                         # same commit, another build run
    report, _ = group_record(world)
    assert any(b["gate"] == "host installer" and b["check"] == "candidate_run_id" for b in report["blocking"])
    vj.write_text(saved)


def test_a_journey_whose_harness_commit_is_not_published_does_not_qualify(world, tmp_path):
    """A journey judged by a harness at another commit than the product counts only if that harness commit is reachable from a reviewed branch."""
    jdir = next(world.manual / g["dir"] for g in world.manifest["manual_gates"] if g["id"] == "integrated-journey-linux-deb")
    jp = jdir / "journey.json"
    saved = jp.read_text()
    pub = tmp_path / "harness-repo"
    pub.mkdir()
    git(pub, "init", "-q")
    (pub / "h.txt").write_text("h")
    git(pub, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "-A")
    git(pub, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "-m", "harness")
    published = git(pub, "rev-parse", "HEAD")
    jp.write_text(json.dumps(dict(json.loads(saved), repo_commit=world.commit, harness_commit="d" * 40)))   # a made-up, never published harness
    report = _evaluate(world.manifest, "presign", world.ev, world.manual, [], T.ARTIFACTS, T.SIGNED, world.commit, harness_repo=pub)
    assert any(b["gate"] == "integrated-journey-linux-deb" and b["check"] == "harness_commit" for b in report["blocking"])
    jp.write_text(json.dumps(dict(json.loads(saved), repo_commit=world.commit, harness_commit=published)))  # a real commit, not on a reviewed branch
    report = _evaluate(world.manifest, "presign", world.ev, world.manual, [], T.ARTIFACTS, T.SIGNED, world.commit, harness_repo=pub)
    assert any(b["check"] == "harness_commit" for b in report["blocking"])
    git(pub, "update-ref", "refs/remotes/origin/main", "HEAD")                                         # published
    report = _evaluate(world.manifest, "presign", world.ev, world.manual, [], T.ARTIFACTS, T.SIGNED, world.commit, harness_repo=pub)
    assert not any(b["check"] == "harness_commit" for b in report["blocking"]) and report["verdict"] == "QUALIFIED", report["blocking"][:3]
    jp.write_text(saved)
