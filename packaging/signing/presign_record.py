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
PRINCIPAL = "redevops-release"
#: the release key the manifest is signed with (packaging/signing/release-signing-key.pub); the record is signed with the same key under another namespace
RELEASE_KEY_FINGERPRINT = "SHA256:wUoE8wxKJpmtTH7GqWXMIl9/BW0SH1Isc5/w9HEiwqA"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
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


def check_signature(record: str, sig: str, pubkey: str, fingerprint: str) -> None:
    for p in (record, sig, pubkey):
        if not os.path.isfile(p):
            raise Refuse(f"{p} is not a file: a record needs its signature and the public key")
    fp = subprocess.run(["ssh-keygen", "-lf", pubkey], capture_output=True, text=True)
    if fp.returncode != 0 or fingerprint not in fp.stdout:
        raise Refuse(f"the public key is not the release key {fingerprint}: {fp.stdout.strip()[:120]}")
    key = Path(pubkey).read_text(encoding="utf-8").strip().splitlines()[0]
    with tempfile.TemporaryDirectory() as tmp:
        signers = Path(tmp) / "allowed_signers"
        signers.write_text(f'{PRINCIPAL} namespaces="{NAMESPACE}" {key}\n', encoding="utf-8")
        with open(record, "rb") as f:
            r = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", PRINCIPAL, "-n", NAMESPACE, "-s", sig], stdin=f, capture_output=True, text=True)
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


def verify(a: argparse.Namespace) -> List[str]:
    problems: List[str] = []
    check_signature(a.record, a.sig, a.pubkey, a.fingerprint)
    try:
        rec = json.loads(Path(a.record).read_text(encoding="utf-8"))
    except ValueError as e:
        raise Refuse(f"the record is not JSON: {e}")
    gr, gr_path = retention(a.repo)
    manifest_path = Path(a.manifest) if a.manifest else Path(a.repo) / "packaging" / "acceptance" / "required_gates.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # schema and origin
    need(rec.get("schema") == "redevops.presign-record/1", f"schema is {rec.get('schema')!r}", problems)
    need(rec.get("stage") == a.stage, f"stage {rec.get('stage')!r} is not the stage asked for ({a.stage})", problems)
    pb = rec.get("produced_by") or {}
    need(pb.get("tool") == "gate_retention.py" and pb.get("scope") == "presign", "the record was not produced by gate_retention.py at scope presign", problems)
    need(pb.get("tool_sha256") == sha256_file(str(gr_path)), "the record was made by another version of gate_retention.py than the one in this checkout", problems)
    need(pb.get("manifest_sha256") == gr.manifest_digest(manifest), "the record was made against another required_gates.json than the one in this checkout", problems)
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
    classes = {g["id"]: g.get("class") for k in ("candidate_gates", "upgrade_gates", "manual_gates") for g in manifest[k]}
    for unit in gr.expected_units(manifest, "presign"):
        if unit not in satisfied:
            problems.append(f"mandatory gate not satisfied in the record: {unit[0]} on {unit[1]}")
            continue
        base = unit[0]
        base = next((i for i in classes if base == i or base.startswith(i + " ")), None)
        want = "installed-test" if unit[0].startswith("step ") else classes.get(base)
        need(satisfied[unit] == want, f"{unit[0]} on {unit[1]}: evidence class {satisfied[unit]!r} where the list declares {want!r}", problems)
    for cls in sorted({c for c in classes.values() if c}):
        need(rec.get("by_class", {}).get(cls, {}).get("satisfied", 0) > 0 and rec.get("by_class", {}).get(cls, {}).get("blocking", 0) == 0, f"no satisfied evidence of class {cls}, or a blocking one", problems)

    # the UI the evidence ran on
    ui = rec.get("ui") or []
    need(len(ui) == len(manifest["variants"]) and all(u.get("override") is False for u in ui), "ui.override is not false on every variant", problems)
    need(len({u.get("fingerprint") for u in ui}) == 1, "the variants did not serve one UI", problems)

    # the independent black-box result, bound to the package and the installers
    bb = rec.get("blackbox") or {}
    arts = rec.get("artifacts") or {}
    need(sorted(arts) == sorted(manifest["variants"]) and all(HEX64.match(str(v)) for v in arts.values()), "the record does not name a sha256 for each of the seven installers", problems)
    need(bb.get("package_sha256") == gr.blackbox_package_digest(manifest, arts), "the black-box result is not bound to the package digest of these installers", problems)
    need(bb.get("artifacts") == arts, "the black-box result names other installers than the record", problems)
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
    links = json.loads(Path(a.links).read_text(encoding="utf-8"))
    if rec.get("stage") != "presign":
        raise Refuse("link starts from a pre-sign record")
    for v, entry in links.items():
        if rec["artifacts"].get(v) != entry.get("unsigned_sha256") or not HEX64.match(str(entry.get("signed_sha256"))):
            raise Refuse(f"{v}: the signing link does not start from the qualified installer")
    out = dict(rec, stage="postsign", presign_record_sha256=sha256_file(a.record), signed_links=links)
    Path(a.out).write_text(json.dumps(out, indent=1, sort_keys=True) + "\n", encoding="utf-8")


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
    v.add_argument("--record-only", action="store_true", help="check the record itself (a fail-fast step before the bytes exist); the step that signs must still name its bytes")
    lk = sub.add_parser("link")
    lk.add_argument("--record", required=True)
    lk.add_argument("--links", required=True)
    lk.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    try:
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
