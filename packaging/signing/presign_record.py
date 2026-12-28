#!/usr/bin/env python3
"""The pre-sign qualification record: verify it, and link it to what signing produced. Standard library only (ssh-keygen and git are called).

    presign_record.py verify --record R --sig S --pubkey K --manifest M --repo DIR --commit C --tree T --stage presign|postsign
                             [--artifact "variant=sha256" ...] [--file "variant=PATH" ...] [--require-variant V ...]
                             [--inner FILE]   (a REQUESTS.sha256-style list of the unsigned inner files about to be signed)
    presign_record.py link   --record R --links L --out OUT        (the post-sign record: unsigned sha256 -> signed sha256, to be signed again)

A signing step or a publication step runs `verify` first and stops on any non-zero status. The record is made by `gate_retention.py --scope presign --record-out` and signed
by the owner with the release key (`ssh-keygen -Y sign -n redevops-presign@v1`). Every check below has a negative control in tests/test_presign_record.py.

What it protects against: a record that was edited (the signature), a record for another commit or tree, another build of an installer (every sha256 must be named), a record
from a report that was not QUALIFIED or not at scope presign, a gate list that shrank (the expected list is rebuilt from the repository's own required_gates.json, not read from the
record), one evidence class standing in for another, a UI override, a missing or mismatched independent black-box result, evidence that was withdrawn.
What it does not: a person with write access to an unprotected branch can change this script, the workflow that calls it and the public key together; the protections there
are the protected branch, required review of workflow and signing files, and the owner's key, which no workflow holds. It also cannot tell that the people who made the evidence
did what the files say.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

NAMESPACE = "redevops-presign@v1"
#: the owner's signature on the report of the release-scope gate (gate_retention.py --scope release --out): the publication step requires it, bound to the same post-sign record it verifies
REPORT_NAMESPACE = "redevops-release-gate@v1"
PRINCIPAL = "redevops-release"
#: the release key the manifest is signed with (packaging/signing/release-signing-key.pub); the record is signed with the same key under another namespace
RELEASE_KEY_FINGERPRINT = "SHA256:wUoE8wxKJpmtTH7GqWXMIl9/BW0SH1Isc5/w9HEiwqA"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
WINDOWS_LINKED = ("windows-x64 (msi)", "windows-x64 (nsis exe)")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
#: the record of some platform groups (gate_retention.py --groups): it names its groups; schema /1 is the record of every variant
GROUP_SCHEMA = "redevops.presign-record/2"
HERE = Path(__file__).resolve().parent


class Refuse(Exception):
    pass


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def retention(repo: str):
    """gate_retention.py of the checkout being verified against: the same tool that made the record, found beside the manifest."""
    path = Path(repo) / "packaging" / "acceptance" / "gate_retention.py"
    spec = importlib.util.spec_from_file_location("gate_retention_for_verify", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gate_retention_for_verify"] = mod
    spec.loader.exec_module(mod)
    return mod, path


def check_signature(record: str, sig: str, pubkey: str, fingerprint: str, namespace: str = NAMESPACE) -> None:
    for p in (record, sig, pubkey):
        if not os.path.isfile(p):
            raise Refuse(f"{p} is not a file: a record needs its signature and the public key")
    fp = subprocess.run(["ssh-keygen", "-lf", pubkey], capture_output=True, text=True)
    if fp.returncode != 0 or fingerprint not in fp.stdout:
        raise Refuse(f"the public key is not the release key {fingerprint}: {fp.stdout.strip()[:120]}")
    key = Path(pubkey).read_text(encoding="utf-8").strip().splitlines()[0]
    with tempfile.TemporaryDirectory() as tmp:
        signers = Path(tmp) / "allowed_signers"
        signers.write_text(f'{PRINCIPAL} namespaces="{namespace}" {key}\n', encoding="utf-8")
        with open(record, "rb") as f:
            r = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", PRINCIPAL, "-n", namespace, "-s", sig], stdin=f, capture_output=True, text=True)
    if r.returncode != 0:
        raise Refuse(f"the signature does not verify (record altered, wrong key or wrong namespace): {(r.stdout + r.stderr).strip()[:160]}")


def need(cond: bool, message: str, problems: List[str]) -> None:
    if not cond:
        problems.append(message)


def inner_hashes(path: str) -> Dict[str, str]:
    """REQUESTS.sha256 style: lines of '<sha256>  <name>' (the name may be a path)."""
    out: Dict[str, str] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and HEX64.match(parts[0]):
            out[os.path.basename(parts[1].strip())] = parts[0]
    return out


#: What the Windows arm64 (Microsoft Store track) build needs, beside its signatures: it is NOT one of the seven variants and never enters their manifest or record. These are the
#: checks of its own evidence (EVIDENCE-windows-arm64.txt), made on the SIGNED bytes by the signing workflow's install-smoke job (windows_arm64_store_track.py): a Store
#: upload takes only a run whose arm64-store-track results have every row passed. They cannot be in the pre-sign record: they need the signed files.
ARM64_STORE_TRACK = ("Authenticode of every signed payload and both installers", "the extracted content of each installer is the qualified payloads signed, nothing else",
                     "MSI platform is Arm64", "launcher and sidecar are PE machine 0xAA64", "MSI installed, control plane started and native_check run on a windows-11-arm runner, uninstalled",
                     "NSIS installed, control plane started and native_check run on a windows-11-arm runner, uninstalled")
#: The rows that are checkable on the UNSIGNED prebuild (windows_arm64_store_track.py presign): the arm64 pre-sign record must carry them as passed, and the signing
#: guard refuses without them. Each is checked again on the signed bytes, with the rest of ARM64_STORE_TRACK.
ARM64_PRESIGN = (ARM64_STORE_TRACK[2], ARM64_STORE_TRACK[3])
ARM64_SCHEMA = "redevops.presign-record-arm64/2"


def verify_arm64(a: argparse.Namespace) -> List[str]:
    problems: List[str] = []
    check_signature(a.record, a.sig, a.pubkey, a.fingerprint)
    rec = json.loads(Path(a.record).read_text(encoding="utf-8"))
    need(rec.get("schema") == ARM64_SCHEMA and rec.get("stage") == "presign", f"schema {rec.get('schema')!r} stage {rec.get('stage')!r}", problems)
    cand = rec.get("candidate") or {}
    need(cand.get("commit") == a.commit and cand.get("tree") == a.tree, "the record names another commit or tree", problems)
    arts = rec.get("artifacts") or {}
    need(sorted(arts) == ["windows-arm64 (msi)", "windows-arm64 (nsis exe)"] and all(HEX64.match(str(v)) for v in arts.values()), "the record does not name exactly the two arm64 installers by sha256 (it is not a seven-variant record)", problems)
    need(bool(rec.get("windows_arm64_payloads")) and (rec.get("windows_arm64_prebuild") or {}).get("manifest_sha256"), "the record names no arm64 payloads or prebuild", problems)
    pc = rec.get("presign_checks") or {}
    done = {r.get("check"): r.get("status") for r in pc.get("results", [])}
    need(sorted(r.get("check") for r in pc.get("results", [])) == sorted(ARM64_PRESIGN), "the record's pre-sign checks are not exactly the arm64 pre-sign rows", problems)
    for name in ARM64_PRESIGN:
        need(done.get(name) == "pass", f"arm64 pre-sign check not passed in the record: {name}", problems)
    need(bool(pc.get("manifest_sha256")) and pc.get("manifest_sha256") == (rec.get("windows_arm64_prebuild") or {}).get("manifest_sha256"),
         "the pre-sign checks were made on another prebuild manifest", problems)
    for name in a.artifact or []:
        n, _, d = name.rpartition("=")
        need(arts.get(n) == d, f"{n}: sha256 {d[:12]} is not the record's", problems)
    if a.inner:
        got = inner_hashes(a.inner)
        want = rec.get("windows_arm64_inner") or {}
        need(bool(got) and bool(want), "the unsigned inner files cannot be compared", problems)
        for n, d in got.items():
            need(d in want.values(), f"inner file {n}: sha256 {d[:12]} is not one of the qualified arm64 payloads", problems)
    need(bool(a.artifact) or bool(a.inner) or a.record_only, "no artifact was named", problems)
    return problems


def verify(a: argparse.Namespace) -> List[str]:
    if getattr(a, "kind", "x64") == "arm64":
        return verify_arm64(a)
    problems: List[str] = []
    check_signature(a.record, a.sig, a.pubkey, a.fingerprint)
    try:
        rec = json.loads(Path(a.record).read_text(encoding="utf-8"))
    except ValueError as e:
        raise Refuse(f"the record is not JSON: {e}")
    gr, gr_path = retention(a.repo)
    manifest_path = Path(a.manifest) if a.manifest else Path(a.repo) / "packaging" / "acceptance" / "required_gates.json"
    full_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    # a group record (schema /2) qualifies its platform groups only: the expected gates are the repository's list as those groups see it (gate_retention.select_groups),
    # never the record's own; a record of every variant (schema /1) is the whole list
    groups = rec.get("groups")
    try:
        manifest = gr.select_groups(full_manifest, list(groups)) if rec.get("schema") == GROUP_SCHEMA else full_manifest
    except (gr.Misconfigured, TypeError) as e:
        raise Refuse(f"the record's groups are not groups of this list: {e}")
    for g in getattr(a, "group", None) or []:
        need(groups is None or g in groups, f"the record does not qualify the group {g} (it is of {groups})", problems)

    # schema and origin
    need((rec.get("schema") == "redevops.presign-record/1" and groups is None) or (rec.get("schema") == GROUP_SCHEMA and isinstance(groups, list) and groups == sorted(groups) and groups),
         f"schema is {rec.get('schema')!r} with groups {groups!r}", problems)
    need(rec.get("stage") == a.stage, f"stage {rec.get('stage')!r} is not the stage asked for ({a.stage})", problems)
    pb = rec.get("produced_by") or {}
    need(pb.get("tool") == "gate_retention.py" and pb.get("scope") == "presign", "the record was not produced by gate_retention.py at scope presign", problems)
    need(pb.get("tool_sha256") == sha256_file(str(gr_path)), "the record was made by another version of gate_retention.py than the one in this checkout", problems)
    need(pb.get("manifest_sha256") == gr.manifest_digest(full_manifest), "the record was made against another required_gates.json than the one in this checkout", problems)
    need(rec.get("verdict") == "QUALIFIED" and not rec.get("blocking") and not rec.get("excepted"), "the verdict is not plain QUALIFIED (no blocking finding, no listed exception)", problems)

    # identities
    cand = rec.get("candidate") or {}
    need(cand.get("commit") == a.commit and HEX40.match(str(a.commit)), f"the record names commit {cand.get('commit')!r}, not {a.commit}", problems)
    need(cand.get("tree") == a.tree, f"the record names tree {cand.get('tree')!r}, not {a.tree}", problems)
    for key, path in (("requirements_lock_sha256", "packaging/requirements.lock"), ("uv_lock_sha256", "uv.lock"), ("toolchain_env_sha256", "packaging/toolchain.env"),
                      ("ui_lock_sha256", "packaging/projects_ui.lock.json")):
        try:
            actual = gr.git_show_sha(a.repo, a.commit, path)
        except subprocess.CalledProcessError:
            actual = None
        need(HEX64.match(str(cand.get(key))) is not None and cand.get(key) == actual, f"{key}: the record has {str(cand.get(key))[:12]}, the commit has {str(actual)[:12]}", problems)
    try:
        lock = json.loads(subprocess.run(["git", "-C", a.repo, "show", f"{a.commit}:packaging/projects_ui.lock.json"], capture_output=True, text=True, check=True).stdout)
        need(cand.get("ui_asset_sha256") == lock.get("sha256") and HEX64.match(str(cand.get("ui_asset_sha256"))) is not None, "the UI bundle hash differs from packaging/projects_ui.lock.json", problems)
    except (subprocess.CalledProcessError, ValueError):
        problems.append("packaging/projects_ui.lock.json could not be read at the commit")

    # every mandatory gate, from the repository's own list; evidence classes as declared there
    satisfied = {(g.get("gate"), g.get("variant")): g.get("class") for g in rec.get("satisfied_gates", [])}
    classes = {g["id"]: g.get("class") for k in ("candidate_gates", "upgrade_gates", "manual_gates") for g in full_manifest[k]}
    for unit in gr.expected_units(manifest, "presign"):
        if unit not in satisfied:
            problems.append(f"mandatory gate not satisfied in the record: {unit[0]} on {unit[1]}")
            continue
        base = unit[0]
        base = next((i for i in classes if base == i or base.startswith(i + " ")), None)
        want = "installed-test" if unit[0].startswith("step ") else classes.get(base)
        need(satisfied[unit] == want, f"{unit[0]} on {unit[1]}: evidence class {satisfied[unit]!r} where the list declares {want!r}", problems)
    for cls in sorted({g.get("class") for k in ("candidate_gates", "upgrade_gates", "manual_gates") for g in manifest[k] if g.get("class")}):
        need(rec.get("by_class", {}).get(cls, {}).get("satisfied", 0) > 0 and rec.get("by_class", {}).get(cls, {}).get("blocking", 0) == 0, f"no satisfied evidence of class {cls}, or a blocking one", problems)

    # the UI the evidence ran on
    ui = rec.get("ui") or []
    need(len(ui) == len(manifest["variants"]) and all(u.get("override") is False for u in ui), "ui.override is not false on every variant", problems)
    need(len({u.get("fingerprint") for u in ui}) == 1, "the variants did not serve one UI", problems)

    # the independent black-box result, bound to the package and the installers
    bb = rec.get("blackbox") or {}
    arts = rec.get("artifacts") or {}
    need(sorted(arts) == sorted(manifest["variants"]) and all(HEX64.match(str(v)) for v in arts.values()), f"the record does not name a sha256 for each of its {len(manifest['variants'])} installers", problems)
    if groups is None:
        need(bb.get("package_sha256") == gr.blackbox_package_digest(full_manifest, arts), "the black-box result is not bound to the package digest of these installers", problems)
        need(bb.get("artifacts") == arts, "the black-box result names other installers than the record", problems)
    else:                                       # the party's package may hold more than these groups' installers: it holds these exact ones, and its digest is of that package
        bb_arts = bb.get("artifacts") if isinstance(bb.get("artifacts"), dict) else {}
        need(bool(bb_arts) and bb.get("package_sha256") == gr.blackbox_package_digest(full_manifest, bb_arts), "the black-box result is not bound to the package digest of the installers it names", problems)
        need(bool(arts) and all(bb_arts.get(v) == d for v, d in arts.items()), "the black-box package does not hold this record's installers", problems)
        host = rec.get("host_artifacts") if isinstance(rec.get("host_artifacts"), dict) else {}
        for v in gr.host_variants(manifest):
            need(HEX64.match(str(host.get(v))) is not None, f"a product-wide gate ran on {v}, outside these groups: the record names no installer for it (host_artifacts)", problems)
            hb = (rec.get("host_bindings") or {}).get(v) if isinstance(rec.get("host_bindings"), dict) else None
            need(isinstance(hb, dict) and hb.get("sha256") == host.get(v) and hb.get("candidate_head_sha") == (rec.get("candidate") or {}).get("commit"),
                 f"the installer of {v} that product-wide gates ran on is not bound to this record's commit (host_bindings): a gate on an installer of another commit does not qualify these groups", problems)
    need(HEX64.match(str(bb.get("result_sha256"))) is not None and rec.get("evidence_files", {}).get("manual/independent-blackbox/result.json") == bb.get("result_sha256"), "the independent black-box result is absent from the record", problems)

    # withdrawn evidence
    bad = {e["sha256"] for e in manifest.get("invalid_evidence", [])}
    need(not (bad & set((rec.get("evidence_files") or {}).values())), "the record's evidence includes a file that was invalidated", problems)
    need((rec.get("invalid_evidence") or {}).get("listed") == len(manifest.get("invalid_evidence", [])), "the record was checked against another list of invalid evidence", problems)

    # the bytes being signed or published
    links = rec.get("signed_links") or {}
    if a.stage == "postsign":
        need(HEX64.match(str(rec.get("presign_record_sha256"))) is not None, "a post-sign record names the pre-sign record it extends", problems)
        for v, link_ in links.items():
            need(arts.get(v) == link_.get("unsigned_sha256"), f"{v}: the signing link starts from {str(link_.get('unsigned_sha256'))[:12]}, not the qualified installer {str(arts.get(v))[:12]}", problems)
    named: List[Tuple[str, str]] = []
    for item in a.artifact or []:
        name, _, digest = item.rpartition("=")
        named.append((name, digest))
    for item in a.file or []:
        name, _, path = item.rpartition("=")
        if not os.path.isfile(path):
            problems.append(f"{name}: {path} is not a file")
            continue
        named.append((name, sha256_file(path)))
    need(bool(named) or bool(a.inner) or a.record_only, "no artifact was named: a record is verified against the bytes being signed or published", problems)
    for name, digest in named:
        want = arts.get(name) if a.stage == "presign" else (links.get(name) or {}).get("signed_sha256")
        need(HEX64.match(digest) is not None and digest == want, f"{name}: sha256 {digest[:12]} is not the one the record names for it ({str(want)[:12]})", problems)
    for v in a.require_variant or []:
        need(any(n == v for n, _ in named), f"{v} was not among the artifacts named", problems)
    if a.inner:
        inner = rec.get(a.inner_key) or {}
        got = inner_hashes(a.inner)
        need(bool(inner) and bool(got), f"the unsigned inner files cannot be compared: the record's {a.inner_key} or the request list has none", problems)
        for name, digest in got.items():
            need(inner.get(name) == digest or digest in inner.values(), f"inner file {name}: sha256 {digest[:12]} is not one of the qualified installer's inner files", problems)
    return problems


def link(a: argparse.Namespace) -> None:
    rec = json.loads(Path(a.record).read_text(encoding="utf-8"))
    links = json.loads(Path(a.links).read_text(encoding="utf-8")) if a.links else {}
    extra = {}
    if getattr(a, "windows_link", None):
        wl = json.loads(Path(a.windows_link).read_text(encoding="utf-8"))
        if wl.get("schema") != "redevops.windows-signing-link/1" or wl.get("arch") != "x64":
            raise Refuse("the Windows signing link is not an x64 redevops.windows-signing-link/1")
        if (rec.get("windows_prebuild") or {}).get("manifest_sha256") != wl.get("prebuild_manifest_sha256") or wl.get("source", {}).get("commit") != rec.get("candidate", {}).get("commit"):
            raise Refuse("the Windows signing link is not of the prebuild and commit this record names")
        for variant, kind in (("windows-x64 (msi)", "msi"), ("windows-x64 (nsis exe)", "nsis")):
            links[variant] = {"unsigned_sha256": wl["installers"][kind]["unsigned_sha256"], "signed_sha256": wl["installers"][kind]["signed_sha256"]}
        want = {p["role"]: p["sha256"] for p in rec.get("windows_payloads", [])}
        if {p["role"]: p["unsigned_sha256"] for p in wl.get("payloads", [])} != want or not want:
            raise Refuse("the unsigned payloads of the Windows signing link are not the record's")
        results = getattr(a, "windows_results", None)
        if not results:
            raise Refuse("--windows-link needs --windows-results: the post-sign record binds the post-signing qualification's results by their hash")
        problems = post_sign_results_problems(results)
        if problems:
            raise Refuse("the post-signing qualification did not pass: " + "; ".join(problems)[:300])
        extra = {"windows_signing_link_sha256": sha256_file(a.windows_link), "windows_signed_payloads": wl["payloads"], "windows_post_sign_results_sha256": sha256_file(results)}
    if rec.get("stage") != "presign":
        raise Refuse("link starts from a pre-sign record")
    if not links:
        raise Refuse("nothing to link: give --links or --windows-link")
    for v, entry in links.items():
        if rec["artifacts"].get(v) != entry.get("unsigned_sha256") or not HEX64.match(str(entry.get("signed_sha256"))):
            raise Refuse(f"{v}: the signing link does not start from the qualified installer")
    out = dict(rec, stage="postsign", presign_record_sha256=sha256_file(a.record), signed_links=links, **extra)
    Path(a.out).write_text(json.dumps(out, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def post_sign_results_problems(results_path: str) -> List[str]:
    """The post-sign results are exactly the rows windows_prebuild_manifest.POST_SIGN_ROWS names, each once, all PASS, and nothing in problems."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import windows_prebuild_manifest as wpm
    res = json.loads(Path(results_path).read_text(encoding="utf-8"))
    names = [r.get("name") for r in res.get("results", [])]
    out: List[str] = []
    if sorted(names) != sorted(wpm.POST_SIGN_ROWS):
        out.append("the rows are not exactly the ones the post-signing qualification writes")
    if res.get("problems") or any(r.get("status") != "PASS" for r in res.get("results", [])) or not res.get("results"):
        out.append("a check is not PASS: " + "; ".join(str(x) for x in (res.get("problems") or ["a row is not PASS"]))[:200])
    return out


def windows_link_check(record_path: str, link_path: str, results_path: str) -> List[str]:
    """What the publication of the signed Windows installers needs of the post-signing qualification: its signing link is the one the owner-signed post-sign record names, and
    every post-signing check passed."""
    rec = json.loads(Path(record_path).read_text(encoding="utf-8"))
    problems: List[str] = []
    if rec.get("stage") != "postsign":
        return ["the record is not a post-sign record"]
    if sha256_file(link_path) != rec.get("windows_signing_link_sha256"):
        problems.append("the signing link is not the one the post-sign record names (windows_signing_link_sha256)")
    if sha256_file(results_path) != rec.get("windows_post_sign_results_sha256"):
        problems.append("the post-signing results are not the ones the post-sign record names (windows_post_sign_results_sha256)")
    problems += ["the post-signing qualification did not pass: " + p for p in post_sign_results_problems(results_path)]
    link = json.loads(Path(link_path).read_text(encoding="utf-8"))
    if {p["role"]: p["unsigned_sha256"] for p in link.get("payloads", [])} != {p["role"]: p["sha256"] for p in rec.get("windows_payloads", [])}:
        problems.append("the signing link's unsigned payloads are not the record's")
    for variant, kind in (("windows-x64 (msi)", "msi"), ("windows-x64 (nsis exe)", "nsis")):
        if (rec.get("signed_links", {}).get(variant) or {}).get("signed_sha256") != (link.get("installers", {}).get(kind) or {}).get("signed_sha256"):
            problems.append(f"{variant}: the signing link's signed installer is not the record's")
    return problems


def gate_report_problems(report_path: str, sig: str, pubkey: str, fingerprint: str, record_path: str, repo: str, commit: str, require_gate: List[str]) -> List[str]:
    """The publication step's evidence that the release-scope gate ran on THIS post-sign record: the report of `gate_retention.py --scope release` is signed by the owner (the release key,
    namespace REPORT_NAMESPACE), was made by this checkout's gate and manifest, names the sha256 of the very record file the publication verified (and says it checked that record's owner
    signature and its signed links), is of this commit, names the signed installers the record links, holds every release-scope unit as satisfied (or excepted by an exception bound to this
    candidate and signed by the owner), and holds the gates named by --require-gate."""
    check_signature(report_path, sig, pubkey, fingerprint, REPORT_NAMESPACE)
    problems: List[str] = []
    try:
        rep = json.loads(Path(report_path).read_text(encoding="utf-8"))
        rec = json.loads(Path(record_path).read_text(encoding="utf-8"))
    except ValueError as e:
        raise Refuse(f"the report or the record is not JSON: {e}")
    gr, gr_path = retention(repo)
    full_manifest = json.loads((Path(repo) / "packaging" / "acceptance" / "required_gates.json").read_text(encoding="utf-8"))
    groups = rec.get("groups") if rec.get("schema") == GROUP_SCHEMA else None
    try:
        manifest = gr.select_groups(full_manifest, list(groups)) if groups else full_manifest
    except (gr.Misconfigured, TypeError) as e:
        raise Refuse(f"the record's groups are not groups of this list: {e}")
    need((rep.get("groups") or None) == (groups or None), f"the report is of the groups {rep.get('groups')}, the record of {groups}", problems)
    need(rec.get("schema") in ("redevops.presign-record/1", GROUP_SCHEMA) and (rec.get("schema") == GROUP_SCHEMA) == bool(rec.get("groups")), "the record is neither a record of every variant nor a group record", problems)
    need(rep.get("scope") == "release", f"the report is of scope {rep.get('scope')!r}, not release", problems)
    need(rep.get("verdict") in ("QUALIFIED", "QUALIFIED WITH LISTED EXCEPTIONS") and rep.get("blocking") == [], f"the release-scope verdict is {rep.get('verdict')!r} with blocking findings", problems)
    need(rep.get("tool_sha256") == sha256_file(str(gr_path)), "the report was made by another version of gate_retention.py than the one in this checkout", problems)
    need((rep.get("evidence_record") or {}).get("manifest_sha256") == gr.manifest_digest(full_manifest), "the report was made against another required_gates.json than the one in this checkout", problems)
    need(rep.get("post_sign_record_sha256") == sha256_file(record_path), "the report was made with another post-sign record than the one this publication verifies", problems)
    need(rep.get("post_sign_authenticated") is True, "the report does not say that the gate verified the post-sign record's owner signature", problems)
    need(rep.get("candidate_commit") == commit and (rec.get("candidate") or {}).get("commit") == commit, "the report or the record is of another commit than the one published", problems)
    links = rec.get("signed_links") or {}
    ev = rep.get("evidence_record") or {}
    need(rec.get("stage") == "postsign", "the record is not a post-sign record", problems)
    # an empty or partial signed_links must not make the installer match below vacuous. A group record links every installer it qualifies (an installer that is not signed,
    # a Linux package, is linked to itself); the record of every variant links the Windows installers, as before
    for variant in (manifest["variants"] if groups else WINDOWS_LINKED):
        need(isinstance(links.get(variant), dict) and HEX64.match(str(links[variant].get("signed_sha256"))) is not None, f"the record links no signed {variant}", problems)
    named_tools = rep.get("nsis_tools_sha256")
    need(isinstance(named_tools, dict) and bool(named_tools), "the report does not name the sha256 of the NSIS verification's tools (nsis_tools_sha256)", problems)
    for name in ("nsis_captures.py", "nsis_state_diff.py", "nsis-declared-footprint.json"):
        here = Path(repo) / "packaging" / "signing" / name
        need(isinstance(named_tools, dict) and here.is_file() and named_tools.get(name) == sha256_file(str(here)),
             f"{name}: the report was made with another version than this checkout's (or the file is missing)", problems)
    for variant, link_ in links.items():
        need((ev.get("signed_artifacts") or {}).get(variant) == link_.get("signed_sha256") and (ev.get("candidate_artifacts") or {}).get(variant) == link_.get("unsigned_sha256"),
             f"{variant}: the report names other installers than the post-sign record links", problems)
    satisfied = {(g.get("gate"), g.get("variant")) for g in rep.get("satisfied_gates", [])}
    excepted = {(e.get("gate"), e.get("variant")): e for e in rep.get("excepted", [])}
    for unit in gr.expected_units(manifest, "release"):
        need(unit in satisfied or unit in excepted, f"release-scope unit not satisfied in the report: {unit[0]} on {unit[1]}", problems)
    for gate in require_gate:
        need(any(g == gate for g, _ in satisfied | set(excepted)), f"the gate {gate} is not in the report", problems)
    for key, e in excepted.items():
        signed = (links.get(e.get("variant")) or {}).get("signed_sha256") or (ev.get("signed_artifacts") or {}).get(e.get("variant"))
        need(e.get("candidate_commit") == commit and e.get("installer_sha256") == signed and str(e.get("approver", "")).startswith("release key SHA256:"),
             f"exception on {key[0]} ({key[1]}) is not bound to this candidate and signed by the owner", problems)
    return problems


def make_arm64(a: argparse.Namespace) -> dict:
    """The separate pre-sign record of the Windows arm64 (Store track) build: its own commit, installers, payloads and the pre-sign checks made on its UNSIGNED bytes
    (windows_arm64_store_track.py presign). Never the seven-variant record. The Store-track rows that need the signed files are made by the signing run itself."""
    gr, _ = retention(a.repo)
    m = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    if m.get("arch") != "arm64" or m["source"] != {"commit": a.commit, "tree": a.tree}:
        raise Refuse("the manifest is not an arm64 prebuild manifest of this commit and tree")
    tree = subprocess.run(["git", "-C", a.repo, "rev-parse", f"{a.commit}^{{tree}}"], capture_output=True, text=True, check=True).stdout.strip()
    if tree != a.tree:
        raise Refuse("the tree is not the commit's")
    checks = json.loads(Path(a.presign_checks).read_text(encoding="utf-8"))
    results = checks.get("results") or []
    if checks.get("manifest_sha256") != sha256_file(a.manifest):
        raise Refuse("the pre-sign checks were made on another prebuild manifest")
    if sorted(r.get("check") for r in results) != sorted(ARM64_PRESIGN) or any(r.get("status") != "pass" for r in results):
        raise Refuse("the arm64 pre-sign checks are not every pre-sign row, passed")
    return {"schema": ARM64_SCHEMA, "stage": "presign",
            "produced_by": {"tool": "presign_record.py make-arm64", "tool_sha256": sha256_file(__file__)},
            "candidate": {"commit": a.commit, "tree": a.tree, **{k: gr.git_show_sha(a.repo, a.commit, path) for k, path in (("requirements_lock_sha256", "packaging/requirements.lock"), ("uv_lock_sha256", "uv.lock"),
                                                                                                                         ("toolchain_env_sha256", "packaging/toolchain.env"), ("ui_lock_sha256", "packaging/projects_ui.lock.json"))}},
            "artifacts": {"windows-arm64 (msi)": m["installers"]["msi"]["sha256"], "windows-arm64 (nsis exe)": m["installers"]["nsis"]["sha256"]},
            "windows_arm64_inner": {p["name"]: p["sha256"] for p in m["payloads"]}, "windows_arm64_payloads": [{"role": p["role"], "sha256": p["sha256"]} for p in m["payloads"]],
            "windows_arm64_prebuild": {"run_id": m["workflow"]["run_id"], "manifest_sha256": sha256_file(a.manifest)},
            "presign_checks": {"sha256": sha256_file(a.presign_checks), "manifest_sha256": checks["manifest_sha256"], "msi_template": checks.get("msi_template"),
                               "pe_machines": checks.get("pe_machines"), "results": results}}


def manifest_check(manifest_path: str, record_path: str) -> List[str]:
    """The final release manifest names the SIGNED Windows installers the post-sign record links (the macOS and Linux entries are not touched), and no arm64 file."""
    man = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    rec = json.loads(Path(record_path).read_text(encoding="utf-8"))
    problems: List[str] = []
    if rec.get("stage") != "postsign":
        return ["the record is not a post-sign record"]
    links = rec.get("signed_links") or {}
    seen = {}
    for plat, files in (man.get("platforms") or {}).items():
        for f in files:
            name = str(f.get("name", ""))
            if "arm64" in name.lower() and name.lower().endswith((".msi", "-setup.exe")):
                problems.append(f"{name}: a Windows arm64 file is in the seven-variant manifest (it is a separate Store-track set)")
            variant = "windows-x64 (msi)" if name.endswith("_x64_en-US.msi") or name.endswith(".x64_en-US.msi") else "windows-x64 (nsis exe)" if name.endswith("_x64-setup.exe") or name.endswith(".x64-setup.exe") else None
            if variant:
                seen[variant] = f.get("sha256")
    for variant in ("windows-x64 (msi)", "windows-x64 (nsis exe)"):
        want = (links.get(variant) or {}).get("signed_sha256")
        if seen.get(variant) is None:
            problems.append(f"{variant}: not in the release manifest")
        elif seen[variant] != want:
            problems.append(f"{variant}: the manifest has {str(seen[variant])[:12]}, the signed installer is {str(want)[:12]}")
    return problems


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--record", required=True)
    v.add_argument("--sig", required=True)
    v.add_argument("--pubkey", required=True)
    v.add_argument("--fingerprint", default=RELEASE_KEY_FINGERPRINT)
    v.add_argument("--manifest", help="default: packaging/acceptance/required_gates.json of --repo")
    v.add_argument("--repo", required=True)
    v.add_argument("--commit", required=True)
    v.add_argument("--tree", required=True)
    v.add_argument("--stage", required=True, choices=("presign", "postsign"))
    v.add_argument("--artifact", action="append")
    v.add_argument("--file", action="append")
    v.add_argument("--require-variant", action="append")
    v.add_argument("--inner")
    v.add_argument("--inner-key", default="windows_inner", choices=("windows_inner", "windows_arm64_inner"), help="which qualified inner-file set the request list is compared with")
    v.add_argument("--kind", default="x64", choices=("x64", "arm64"), help="arm64: the separate Store-track record, never the seven-variant one")
    v.add_argument("--record-only", action="store_true", help="check the record itself (a fail-fast step before the bytes exist); the step that signs must still name its bytes")
    v.add_argument("--group", action="append", help="a platform group the record must qualify (a record of every variant qualifies every group)")
    ma = sub.add_parser("make-arm64")
    for n in ("manifest", "presign-checks", "repo", "commit", "tree", "out"):
        ma.add_argument("--" + n, required=True)
    wl = sub.add_parser("windows-link-check")
    for n in ("record", "link", "results"):
        wl.add_argument("--" + n, required=True)
    gc = sub.add_parser("gate-report-check")
    for n in ("report", "sig", "pubkey", "record", "repo", "commit"):
        gc.add_argument("--" + n, required=True)
    gc.add_argument("--fingerprint", default=RELEASE_KEY_FINGERPRINT)
    gc.add_argument("--require-gate", action="append", default=[])
    mc = sub.add_parser("manifest-check")
    mc.add_argument("--manifest", required=True)
    mc.add_argument("--record", required=True)
    lk = sub.add_parser("link")
    lk.add_argument("--record", required=True)
    lk.add_argument("--links")
    lk.add_argument("--windows-link")
    lk.add_argument("--windows-results", help="post-sign-results.json of the same post-signing run: bound into the record by its sha256")
    lk.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "make-arm64":
            Path(a.out).write_text(json.dumps(make_arm64(a), indent=1, sort_keys=True) + "\n", encoding="utf-8")
            print(f"arm64 pre-sign record written: {a.out} (sign it as the pre-sign record: ssh-keygen -Y sign -n {NAMESPACE})")
            return 0
        if a.cmd == "windows-link-check":
            problems = windows_link_check(a.record, a.link, a.results)
            for p in problems:
                print("WINDOWS SIGNING LINK REFUSED: " + p, file=sys.stderr)
            print("" if problems else "the Windows signing link and the post-signing qualification agree with the post-sign record")
            return 1 if problems else 0
        if a.cmd == "gate-report-check":
            problems = gate_report_problems(a.report, a.sig, a.pubkey, a.fingerprint, a.record, a.repo, a.commit, a.require_gate)
            for p in problems:
                print("RELEASE GATE REPORT REFUSED: " + p, file=sys.stderr)
            print("" if problems else "the release-scope gate ran on this post-sign record: " + sha256_file(a.record))
            return 1 if problems else 0
        if a.cmd == "manifest-check":
            problems = manifest_check(a.manifest, a.record)
            for p in problems:
                print("RELEASE MANIFEST REFUSED: " + p, file=sys.stderr)
            print("release manifest names the signed Windows installers" if not problems else "")
            return 1 if problems else 0
        if a.cmd == "link":
            link(a)
            print(f"post-sign record written: {a.out} (sign it with ssh-keygen -Y sign -n {NAMESPACE})")
            return 0
        problems = verify(a)
    except Refuse as e:
        print(f"PRESIGN RECORD REFUSED: {e}", file=sys.stderr)
        return 1
    except (OSError, KeyError, subprocess.CalledProcessError) as e:
        print(f"PRESIGN RECORD REFUSED: cannot verify ({type(e).__name__}: {e})", file=sys.stderr)
        return 1
    if problems:
        print("PRESIGN RECORD REFUSED:", file=sys.stderr)
        for p in problems:
            print("  - " + p, file=sys.stderr)
        return 1
    print(f"pre-sign record verified ({a.stage}): commit {a.commit[:12]}, record sha256 {sha256_file(a.record)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
