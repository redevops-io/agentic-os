#!/usr/bin/env python3
"""May this candidate be called qualified? Compare the evidence of a candidate with the list of gates it MUST have (required_gates.json).

  gate_retention.py --scope ci            --evidence DIR [--exceptions FILE] [--out FILE]
  gate_retention.py --scope qualification --evidence DIR --manual DIR [--exceptions FILE] [--out FILE]
  gate_retention.py --scope release       --evidence DIR --manual DIR [--exceptions FILE] [--out FILE]
  ... --groups linux-deb,linux-appimage [--host-artifacts F] [--blackbox-artifacts F]   one or more platform groups, qualified on their own (select_groups)

  ci             what the candidate acceptance workflow itself produces: the seven installer variants and the upgrade runs
  qualification  ci + what is run by hand on the frozen candidate (real model, installed MCP, native approval, the checks only a person can do)
  release        qualification + what can only be run on the published release (Gate S, published-artifacts acceptance, privacy scan)

--evidence holds one directory per job, each with a variant.json ({"job": "candidate"|"upgrade", "variant": ..., "from": ..., "steps": ...})
beside that job's result files. --manual holds one directory per hand-run gate (the names are in the list), each with its result file and a
tested.json ({"artifact": ..., "sha256": ...}) naming the bytes it ran on.

A gate is satisfied only if its result file is there, holds at least the required checks by name, none failed, and nothing in it was skipped
or unsupported unless that is listed: either in required_gates.json (a standing limit of the product, with its reason) or in --exceptions
for THIS candidate ([{"gate", "variant", "status": "missing"|"skipped"|"unsupported"|"known_defect", "check" (for one check), "reason",
"approved_by"}]; no wildcards). A FAILED check can never be excepted. Workflow steps listed for a variant must have the outcome "success":
a step that was skipped by a condition counts as skipped.

Exit 0: qualified. 3: qualified only with the listed exceptions (they are printed; this is not an unqualified pass). 1: not qualified.
2: the list, the exceptions file or the arguments are wrong."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
#: a harness at another commit than the product qualifies only if that commit was published: reachable from one of these (the reviewed branches)
#: fully qualified: a TAG named origin/main would be resolved before the remote branch (and checkouts fetch every tag)
PUBLISHED_REFS = ("refs/remotes/origin/main", "refs/remotes/origin/release/0.6.0")
SCOPES = ("ci", "qualification", "presign", "release")
#: what a result is evidence OF. One class never stands in for another: a fixture is not a real service, a source test is not an installed test, a person's step stays pending until a
#: person records it. A gate declares its class; the report groups by it.
EVIDENCE_CLASSES = ("fixture", "simulator", "source-test", "installed-test", "real-service", "real-model", "independent-black-box", "manual")
RANK = {name: i for i, name in enumerate(SCOPES)}         # a gate of one scope is also required in every later one
EXCEPTABLE = ("missing", "skipped", "unsupported", "known_defect")
WORDS = {"pass": "pass", "passed": "pass", "success": "pass", "fail": "fail", "failed": "fail", "failure": "fail", "cancelled": "fail", "unsupported": "unsupported",
         "skipped": "skipped", "known_defect": "known_defect"}


class Misconfigured(Exception):
    pass


def normalise(gate: Dict[str, Any], cid: str) -> str:
    """Check ids that carry measurements are compared without them ("normalise": "numbers")."""
    if gate.get("normalise") == "numbers":
        head = re.match(r"XP-\d+\.\d+(?= )", cid)              # the check's own number is its name, not a measurement
        rest = cid[head.end():] if head else cid
        rest = re.sub(r"\[[^\]]*\]", "[..]", rest)
        cid = (head.group(0) if head else "") + re.sub(r"\d+(?:\.\d+)?|\bNone\b", "N", rest)
    return cid


def rows_of(gate: Dict[str, Any], doc: Any) -> List[Tuple[str, str]]:
    """[(check id, status)] of one result document, in the words pass | fail | skipped | unsupported | known_defect | invalid."""
    items = doc
    if gate.get("list"):
        items = doc.get(gate["list"]) if isinstance(doc, dict) else None
    if not isinstance(items, list):
        return []
    out = []
    for r in items:
        if not isinstance(r, dict):
            out.append(("(not a check)", "invalid"))
            continue
        if gate.get("gated_key") and r.get(gate["gated_key"]) is False:
            continue                                           # a note the script itself marks as reported, not gated
        cid = str(r.get(gate.get("id_key", "id"), ""))
        if r.get("skipped"):
            status = "skipped"
        elif "ok" in gate:
            value = r.get(gate["ok"])
            status = "pass" if value is True else "fail" if value is False else "invalid"
        else:
            status = WORDS.get(str(r.get(gate.get("status", "status"), "")).lower(), "invalid")
        out.append((cid, status))
    return out


#: the manual verification of the NSIS setup (packaging/signing/NSIS-MANUAL-VERIFICATION.md): what a person must have done, recorded in one JSON document and attested with an SSH signature
NSIS_SCHEMA = "redevops.nsis-manual-verification/1"
NSIS_NAMESPACE = "redevops-nsis-manual@v1"
NSIS_VARIANT = "windows-x64 (nsis exe)"
NSIS_STEPS = tuple(f"S{i}" for i in range(1, 8))
NSIS_CRITERIA = tuple(f"C{i}" for i in range(1, 15))
REPO_ROOT = HERE.parent.parent
#: the release key's fingerprint (packaging/signing/presign_record.py): the person who attests the NSIS setup is not the one who signs releases
RELEASE_KEY_FINGERPRINT = "SHA256:wUoE8wxKJpmtTH7GqWXMIl9/BW0SH1Isc5/w9HEiwqA"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?$")


SIGNING_DIR = HERE.parent / "signing"
EXCEPTIONS_NAMESPACE = "redevops-gate-exceptions@v1"
REGISTER_NAMESPACE = "redevops-nsis-verifiers@v1"
REGISTER_SCHEMA = "redevops.nsis-verifiers/1"


def signing_module(name: str):
    """A module of packaging/signing, loaded by path (the gate runs with python -I, from anywhere)."""
    import importlib.util
    key = name if name == "nsis_captures" else "gate_signing_" + name
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, SIGNING_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


NSIS_TOOL_FILES = ("nsis_captures.py", "nsis_state_diff.py", "nsis-declared-footprint.json")


def nsis_tools_sha256() -> Dict[str, str]:
    """the sha256 of the files that decide what the NSIS verification accepts (the capture rules and the hard deny list, the diff tool, the declared footprint): the owner-signed report names them"""
    return {n: file_sha256(SIGNING_DIR / n) for n in NSIS_TOOL_FILES if (SIGNING_DIR / n).is_file()}


def file_sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def nsis_attestation(record: Path, sig: Path, allowed_signers: Path, principal: str, release_fingerprint: str = RELEASE_KEY_FINGERPRINT) -> Tuple[str, str]:
    """('', fingerprint of the signing key) when the record is attested: its SSH signature verifies (namespace NSIS_NAMESPACE) under a key that allowed_signers lists for exactly this principal, and
    that key is not the release key. Otherwise (the reason, '')."""
    if not sig.is_file():
        return f"the record has no signature ({sig.name}): an unattested record is not evidence", ""
    if not allowed_signers.is_file():
        return f"the list of verifier keys {allowed_signers.name} is not there", ""
    listed = [l for l in allowed_signers.read_text(encoding="utf-8").splitlines() if l.strip() and not l.lstrip().startswith("#")]
    if not listed:
        return "no verifier key is listed: nobody can attest the NSIS setup yet (the owner lists a person's public key in nsis-verifiers.allowed-signers, by a reviewed change)", ""
    if not principal or not re.fullmatch(r"[A-Za-z0-9._@+-]+", principal):
        return "the performer's principal is empty or not a plain identity", ""
    try:
        with open(record, "rb") as f:
            r = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(allowed_signers), "-I", principal, "-n", NSIS_NAMESPACE, "-s", str(sig)], stdin=f, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return f"the signature could not be checked: {e}", ""
    out = r.stdout + r.stderr
    if r.returncode != 0:
        return f"the signature does not verify for {principal} in the namespace {NSIS_NAMESPACE}: {out.strip()[:160]}", ""
    if release_fingerprint in out:
        return "the record is signed with the release key: the person who verifies the NSIS setup is not the one who signs releases", ""
    m = re.search(r"key (SHA256:\S+)", out)
    return "", (m.group(1) if m else "")


def owner_signature_problem(path: Path, sig: Path, pubkey: Path, fingerprint: str, namespace: str) -> str:
    """'' when path is signed by the release key in this namespace (the owner's signature); otherwise why not."""
    try:
        signing_module("presign_record").check_signature(str(path), str(sig), str(pubkey), fingerprint, namespace)
    except signing_module("presign_record").Refuse as e:
        return str(e)
    except (OSError, subprocess.SubprocessError) as e:
        return f"the signature could not be checked: {e}"
    return ""


def nsis_register_problem(gate: Dict[str, Any], perf: Dict[str, Any], signer_fingerprint: str) -> str:
    """The owner chooses the verifier: the register of verifiers is a file the OWNER signed with the release key (namespace REGISTER_NAMESPACE), and it lists this person's principal, name and
    organisation and the fingerprint of the key that signed the record. The gate cannot know that the person is a person and not an agent: it can only know that the owner named them."""
    reg = REPO_ROOT / str(gate.get("register", ""))
    if not gate.get("register") or not reg.is_file():
        return "the owner has not signed a register of verifiers (" + str(gate.get("register", "")) + "): nobody was chosen by the owner"
    pub = REPO_ROOT / str(gate.get("release_pubkey", ""))
    problem = owner_signature_problem(reg, reg.with_name(reg.name + ".sig"), pub, gate.get("release_fingerprint", RELEASE_KEY_FINGERPRINT), REGISTER_NAMESPACE)
    if problem:
        return "the register of verifiers is not signed by the owner: " + problem
    try:
        doc = json.loads(reg.read_text(encoding="utf-8"))
    except ValueError:
        return "the register of verifiers is not JSON"
    entries = doc.get("verifiers") if isinstance(doc, dict) and doc.get("schema") == REGISTER_SCHEMA else None
    if not isinstance(entries, list):
        return f"the register of verifiers is not of the schema {REGISTER_SCHEMA}"
    for e in entries:
        if isinstance(e, dict) and e.get("principal") == perf.get("principal") and e.get("name") == perf.get("name") and e.get("organisation") == perf.get("organisation") \
                and e.get("key_fingerprint") == signer_fingerprint and signer_fingerprint and isinstance(e.get("handle"), str) and e["handle"].strip() \
                and isinstance(e.get("chosen_by_owner"), str) and e["chosen_by_owner"].strip():
            return ""
    return "the owner's register does not list this principal, name, organisation and the fingerprint of the key that signed the record"


def nsis_manual_rows(doc: Any, gate: Dict[str, Any]) -> List[Tuple[str, str]]:
    """One row per thing the manual verification of the NSIS setup must satisfy. Everything is bound: to the signed setup's sha256, to the frozen unsigned setup's, to the candidate commit, to
    the post-sign record, to the capture files (regular files of the right type, parsing as it, made from each other by this repository's own tool), and to the person by a signature the owner
    can trace to a key the owner listed."""
    if not isinstance(doc, dict):
        return []
    rows: List[Tuple[str, str]] = []

    def row(name: str, ok: bool) -> None:
        rows.append((name, "pass" if ok else "fail"))
    path = Path(gate["_path"]) if gate.get("_path") else None
    folder = path.parent if path else None
    row("the record is of the schema " + NSIS_SCHEMA, doc.get("schema") == NSIS_SCHEMA)
    row("the person recorded a pass", doc.get("result") == "pass")
    cand = doc.get("candidate") if isinstance(doc.get("candidate"), dict) else {}
    want_commit = gate.get("_candidate_commit")
    row("it is of the candidate commit (--candidate-commit)", bool(want_commit) and cand.get("commit") == want_commit)
    inst = doc.get("installer") if isinstance(doc.get("installer"), dict) else {}
    signed = (gate.get("_signed") or {}).get(NSIS_VARIANT)
    row("it names the SIGNED NSIS setup by the sha256 the post-sign record links (--signed-artifacts)", bool(signed) and inst.get("sha256") == signed)
    unsigned = (gate.get("_artifacts") or {}).get(NSIS_VARIANT)
    row("it names the frozen UNSIGNED NSIS setup it was compared with", bool(unsigned) and inst.get("unsigned_sha256") == unsigned and signed != unsigned)
    want_record = gate.get("_post_sign_record_sha256")
    row("it names the post-sign record it was bound to (sha256), and the gate was given that record (--post-sign-record)",
        isinstance(doc.get("post_sign_record_sha256"), str) and bool(HEX64.match(doc["post_sign_record_sha256"])) and bool(want_record) and doc["post_sign_record_sha256"] == want_record)
    perf = doc.get("performer") if isinstance(doc.get("performer"), dict) else {}
    machine = perf.get("machine") if isinstance(perf.get("machine"), dict) else {}
    row("the performer is a named person (principal, name, organisation) who did not author the build and did not sign it, and says so", all(isinstance(perf.get(k), str) and perf[k].strip() for k in ("principal", "name", "organisation", "independence_statement"))
        and perf.get("not_build_author") is True and perf.get("not_signer") is True and perf.get("person") is True)
    row("it was done on a machine that was reverted to a clean snapshot before each install", machine.get("snapshot_reverted") is True and machine.get("virtual") is True and bool(machine.get("os_build")))
    row("it is dated", isinstance(doc.get("date"), str) and bool(ISO_DATE.match(doc["date"])))
    steps = doc.get("steps") if isinstance(doc.get("steps"), dict) else {}
    row("every step " + ", ".join(NSIS_STEPS) + " was done and passed", set(steps) == set(NSIS_STEPS) and all(isinstance(steps[k], dict) and steps[k].get("result") == "pass" and steps[k].get("finished") for k in NSIS_STEPS))
    caps_mod = signing_module("nsis_captures")
    diff_tool, declared = SIGNING_DIR / "nsis_state_diff.py", SIGNING_DIR / "nsis-declared-footprint.json"
    if folder is not None and diff_tool.is_file() and declared.is_file():
        problems = caps_mod.check_record(doc, folder, str(inst.get("name", "")), file_sha256(diff_tool), file_sha256(declared), json.loads(declared.read_text(encoding="utf-8")),
                                        (signing_module("nsis_state_diff"), declared))
    else:
        problems = {k: ["no record folder, or the diff tool or the declared footprint is missing"] for k in ("files", "bindings", "criteria", "context")}
    row("every capture is a regular file of the right type beside the record (no link, at most " + str(caps_mod.MAX_CAPTURE_BYTES >> 20) + " MiB, the sha256 the record names, parsing as its type and as large as a real capture): "
        + ("; ".join(problems["files"])[:300] or "ok"), not problems["files"])
    row("the captures are about each other as they must be (identities, snapshots, diffs made by this repository's tool, nothing flagged, equal installs): " + ("; ".join(problems["bindings"])[:300] or "ok"),
        not problems["bindings"])
    crit = doc.get("criteria") if isinstance(doc.get("criteria"), dict) else {}
    ok_crit = set(crit) == set(NSIS_CRITERIA) and not problems["criteria"]
    if ok_crit:
        for k in NSIS_CRITERIA:
            c = crit[k]
            if not (isinstance(c, dict) and c.get("result") == "pass" and isinstance(c.get("detail"), str) and c["detail"].strip()):
                ok_crit = False
    row("every criterion " + NSIS_CRITERIA[0] + " to " + NSIS_CRITERIA[-1] + " passed, with a detail and evidence that cites the captures of the types it needs: " + ("; ".join(problems["criteria"])[:200] or "ok"), ok_crit)
    row("the user context, the standard-user run, the second run and the limits of the method are stated as the document requires: " + ("; ".join(problems["context"])[:300] or "ok"), not problems["context"])
    row("the setup that was signed behaves exactly as the qualified unsigned setup: no difference is listed", doc.get("differences_from_unsigned") == [])
    fp = gate.get("release_fingerprint", RELEASE_KEY_FINGERPRINT)
    att, signer_fp = nsis_attestation(path, path.with_name(path.name + ".sig"), REPO_ROOT / str(gate.get("allowed_signers", "")), str(perf.get("principal", "")), fp) if path else ("no record path", "")
    row("the record is attested by the person's SSH signature (" + (att or "verified") + ")", att == "")
    reg = nsis_register_problem(gate, perf, signer_fp) if att == "" else "not asked: the record is not attested"
    row("the person is the verifier the owner chose: the owner-signed register lists the principal, name, organisation and key (" + (reg or "listed") + ")", reg == "")
    return rows


def special(kind: str, doc: Any, gate: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Result documents that are not a list of checks: turned into checks here, one per thing that must hold."""
    if kind in ("demo-http", "demo-ui"):
        states = doc.get("states") if isinstance(doc, dict) else None
        if not isinstance(states, dict) or not isinstance(doc.get("problems"), list):
            return []
        out = [("no problem reported", "pass" if not doc["problems"] else "fail")]
        for name, minimum in gate["states"].items():
            s = states.get(name)
            if not isinstance(s, dict):
                out.append((f"state {name}", "missing"))
            elif s.get("skipped"):
                out.append((f"state {name}", "skipped"))       # demo_isolation.py exits 0 when every browser state was skipped
            else:
                reached = all(isinstance(s.get(k), int) and s[k] >= v for k, v in minimum.items())
                out.append((f"state {name}", "pass" if reached and not s.get("problems") else "fail"))
        return out
    if kind == "state-after":
        compared = doc.get("files") if isinstance(doc, dict) else None
        enough = isinstance(compared, list) and len(compared) >= gate.get("min_files", 1)     # "nothing lost" of an empty listing is not a result
        return [(f"at least {gate.get('min_files', 1)} of the previous version's files were compared", "pass" if enough else "fail"),
                ("the previous version's files are kept", "pass" if doc.get("lost") == [] else "fail"),
                ("the candidate served and finished starting", "pass" if doc.get("served") is True and doc.get("ready") is True else "fail")]
    if kind == "privacy":
        if not isinstance(doc, dict) or not isinstance(doc.get("findings"), list):
            return []
        return [(f"at least {gate.get('min_files', 1)} files were scanned", "pass" if doc.get("files", 0) >= gate.get("min_files", 1) else "fail"), (f"the scan looked for at least {gate.get('min_terms', 1)} personal terms and found the copies it planted itself",
                 "pass" if isinstance(doc.get("terms"), int) and doc["terms"] >= gate.get("min_terms", 1) and doc.get("control_planted_terms_found") is True else "fail"),
                ("no finding", "pass" if doc["findings"] == [] else "fail"),
                ("every installer was opened", "pass" if doc.get("installers_not_opened") == [] else "fail")]
    if kind == "document":                  # a result that is one document: its keys and values are judged by require_keys, require_equals and require_numbers
        return [("the document is present and is a record", "pass" if isinstance(doc, dict) and doc else "fail")]
    if kind == "retention-report":          # the report of a retention run on other evidence (the signed Windows installers' acceptance)
        ok = isinstance(doc, dict) and doc.get("verdict") == "QUALIFIED" and doc.get("blocking") == [] and isinstance(doc.get("evidence_record"), dict)
        return [("the retention check of that run says QUALIFIED with nothing blocking", "pass" if ok else "fail"),
                ("it names the installers it ran on", "pass" if ok and isinstance(doc["evidence_record"].get("candidate_artifacts"), dict) and doc["evidence_record"]["candidate_artifacts"] else "fail")]
    if kind == "blackbox":
        return blackbox_rows(doc, gate)
    if kind == "nsis-manual":
        return nsis_manual_rows(doc, gate)
    if kind == "person":
        ok = isinstance(doc, dict) and doc.get("result") == "pass" and doc.get("by") and doc.get("date") and doc.get("evidence")
        return [("a person did it and recorded who, when and the evidence", "pass" if ok else "fail")]
    raise Misconfigured("unknown kind " + kind)


def blackbox_rows(doc: Any, gate: Dict[str, Any]) -> List[Tuple[str, str]]:
    """The independent black-box result (packaging/acceptance/independent-blackbox.md): one row per thing that must hold. The party's independence cannot be checked here: only that
    it is stated, that it says it did not use our test files, and that the result names the same bytes, the same input package and every required case on every variant."""
    if not isinstance(doc, dict) or doc.get("schema") != "redevops.blackbox-result/1":
        return []
    party = doc.get("party") if isinstance(doc.get("party"), dict) else {}
    rows = [("the party is named with its organisation, says it did not use our test files, and states the limits of its independence",
             "pass" if party.get("name") and party.get("organisation") and party.get("used_our_tests") is False and party.get("independence_limits") else "fail"),
            ("the result names the input package it was given (its digest is the one built from the frozen candidate)",
             "pass" if doc.get("package_sha256") and doc.get("package_sha256") in (gate.get("_package_sha256"), gate.get("_package_file_sha256")) else "fail")]
    named = {a.get("variant"): a.get("sha256") for a in doc.get("artifacts", []) if isinstance(a, dict)}
    expected = gate.get("_artifacts") or {}
    cases = {(c.get("variant"), c.get("case")): c.get("result") for c in doc.get("cases", []) if isinstance(c, dict)}
    for variant, digest in sorted(expected.items()):
        rows.append((f"{variant}: the result names the frozen installer's sha256", "pass" if named.get(variant) == digest else "fail"))
        for case in gate.get("required_cases", []):
            result = cases.get((variant, case))
            rows.append((f"{variant}: {case}", "pass" if result == "pass" else "missing" if result in (None, "blocked", "not_run") else "fail"))
    return rows


def judge_gate(gate: Dict[str, Any], path: Path, variant: str) -> List[Dict[str, str]]:
    """The findings of one gate for one variant: [] when it is satisfied. A finding: {status, check, detail}."""
    if not path.is_file():
        return [{"status": "missing", "check": "", "detail": f"no result file {path.name}"}]
    known_bad = invalid_reason(path, gate.get("_invalid", []))
    if known_bad:
        return [{"status": "fail", "check": "", "detail": f"{path.name} is evidence that was invalidated: {known_bad}"}]
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        return [{"status": "fail", "check": "", "detail": f"{path.name} is not JSON: {e}"}]
    kind = gate.get("kind", "checks")
    rows = special(kind, doc, {**gate, "_path": str(path)}) if kind != "checks" else rows_of(gate, doc)
    if not rows:
        return [{"status": "fail", "check": "", "detail": f"{path.name} holds no check: nothing was measured"}]
    out: List[Dict[str, str]] = []
    if isinstance(doc, dict):
        counts = [doc.get("failed"), doc.get("fail"), (doc.get("summary") or {}).get("fail") if isinstance(doc.get("summary"), dict) else None,
                  (doc.get("summary") or {}).get("failed") if isinstance(doc.get("summary"), dict) else None]
        if any(isinstance(c, int) and c > 0 for c in counts) and not any(s == "fail" for _, s in rows):
            out.append({"status": "fail", "check": "", "detail": f"{path.name} counts a failure that no check shows"})
    allowed = {normalise(gate, a["check"]): a["reason"] for a in gate.get("allowed_unsupported", [])}
    passed = 0
    for cid, status in rows:
        if status == "pass":
            passed += 1
        elif status == "unsupported" and normalise(gate, cid) in allowed:
            continue
        else:
            out.append({"status": "fail" if status == "invalid" else status, "check": cid, "detail": "unreadable status" if status == "invalid" else ""})
    if passed < gate.get("min_pass", 1):
        out.append({"status": "fail" if not out else "missing", "check": "", "detail": f"{passed} checks passed; at least {gate.get('min_pass', 1)} are required"})
    have = {normalise(gate, c) for c, _ in rows}
    for want in gate.get("required", []):
        if isinstance(want, dict):                             # only on some operating systems
            if not variant.startswith(tuple(want["variants"])):
                continue
            want = want["check"]
        found = any(h.startswith(normalise(gate, want[:-1])) for h in have) if want.endswith("*") else normalise(gate, want) in have
        if not found:
            out.append({"status": "missing", "check": want, "detail": "a required check is not in the result"})
    if isinstance(doc, dict):
        # A mandatory gate never passes through a skipped test: a skip is not a pass, and the count of tests a script skipped is a finding whatever else it reports.
        skipped = [v for v in (doc.get("skipped"), (doc.get("summary") or {}).get("skipped") if isinstance(doc.get("summary"), dict) else None) if isinstance(v, int) and not isinstance(v, bool)]
        if any(v > 0 for v in skipped):
            out.append({"status": "fail", "check": "skipped", "detail": f"{max(skipped)} tests were skipped: a skipped test is not a pass, and a mandatory gate has none"})
    names_in_result = {c for c, _ in rows}
    for name in gate.get("forbid_checks", []):
        if normalise(gate, name) in {normalise(gate, c) for c in names_in_result}:
            out.append({"status": "fail", "check": name, "detail": "a check that this variant cannot run is in its result: it was reported by something else than the candidate under test"})
    status_of = {normalise(gate, c): st for c, st in rows}
    for name, want in gate.get("require_status", {}).items():
        got = status_of.get(normalise(gate, name))
        if got != want:
            out.append({"status": "fail", "check": name, "detail": f"this check must be reported as {want}, not {got}"})
    for key in gate.get("require_keys", []):
        if not (isinstance(doc, dict) and doc.get(key)):
            out.append({"status": "missing", "check": key, "detail": f"{path.name} has no '{key}'"})
    for dotted, want in gate.get("require_equals", {}).items():
        value = dig(doc, dotted)
        if type(value) is not type(want) or value != want:
            out.append({"status": "fail", "check": dotted, "detail": f"{dotted} is {value!r}; {want!r} is required"})
    for dotted, minimum in gate.get("require_numbers", {}).items():
        value = dig(doc, dotted)
        if not (isinstance(value, (int, float)) and not isinstance(value, bool) and value >= minimum):
            out.append({"status": "fail", "check": dotted, "detail": f"{dotted} is {value!r}; at least {minimum} is required"})
    if gate.get("model_run"):
        out += model_run_findings(doc)
    if gate.get("require_replay"):
        out += replay_findings(doc, path.parent, gate)
    return out


def invalid_reason(path: Path, invalid: List[Dict[str, str]]) -> str:
    """Evidence that was withdrawn is refused by its bytes, and by an INVALID.md written beside it (in its directory or the two above)."""
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    for e in invalid:
        if e["sha256"] == digest:
            return f"{e['name']}: {e['reason']}"
    for d in (path.parent, path.parent.parent, path.parent.parent.parent):
        if (d / "INVALID.md").is_file():
            return f"{d / 'INVALID.md'} marks this directory invalid"
    return ""


def norm(s: str) -> str:
    return " ".join((s or "").split()).casefold()


#: THIS FILE'S OWN COPY of the derivation in functional_gate.py. What the chooser is offered and what it may answer. The prompt offers LINES of the person's documents, each as ``[1.2]`` then ``<<<``, the line, ``>>>``. The model may answer ONE JSON object
#: {"lines": ["1.2", ...]} naming offered identifiers; the product reads the LAST JSON object with a ``lines`` list anywhere in the reply (a code fence or prose around it is discarded unread), and
#: shows nothing else the model wrote. This block re-derives, from the saved request and reply of each call, what the model chose and whether the app applied exactly that; gate_retention.py
#: has its own copy of the same rules (tests/test_gate_retention.py pins that the two agree), so that the final evidence does not rest on this script's own verdict.
LINE_ID = re.compile(r"^\d{1,3}\.\d{1,4}$")
MAX_LINES = 6                      # the most lines the product takes from one choice (agentic_os/knowledge/answer.py MAX_LINES; a test pins the equality): the first six named, the rest ignored
LINE_BLOCK = re.compile(r"\[(\d{1,3}\.\d{1,4})\]\n<<<\n(.*?)\n>>>", re.S)
CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff]+")
CJK_RUN = 6


def prompt_user_text(request_body) -> str:
    try:
        msgs = json.loads(request_body).get("messages", [])
    except (ValueError, AttributeError, TypeError):
        return ""
    users = [str(m.get("content", "")) for m in msgs if isinstance(m, dict) and m.get("role") == "user"]
    return users[-1] if users else ""


def offered_lines_of(request_body) -> dict:
    """{identifier: the line's text} of the DOCUMENT lines a call offered (the blocks between <<< and >>>): not the rules, not the question, not the person's settings."""
    return {i: t for i, t in LINE_BLOCK.findall(prompt_user_text(request_body))}


def prompt_text(request_body) -> str:
    try:
        return "\n".join(str(m.get("content", "")) for m in json.loads(request_body).get("messages", []) if isinstance(m, dict))
    except (ValueError, AttributeError, TypeError):
        return str(request_body)


def selection_ids(raw: str, allowed) -> list:
    """The identifiers the product reads from a model's text (answer.read_identifiers): the last JSON object with a ``lines`` list, deduplicated, the first MAX_LINES; None when there is none, or when ANY item names a line that was not offered (the whole choice is then refused, as the product refuses it)."""
    text = (raw or "")[-100000:]
    dec, found, pos = json.JSONDecoder(), None, text.find("{")
    while pos != -1:
        try:
            obj, end = dec.raw_decode(text, pos)
        except (ValueError, RecursionError):
            pos = text.find("{", pos + 1)
            continue
        if isinstance(obj, dict) and "lines" in obj:
            found = obj
        pos = text.find("{", end if isinstance(obj, dict) else pos + 1)
    if found is None or not isinstance(found.get("lines"), list):
        return None
    ids = []
    for item in found["lines"]:
        if not isinstance(item, str) or item not in allowed:
            return None
        if item not in ids:
            ids.append(item)
    return ids[:MAX_LINES]


#: the app's connection test when a model is saved with its name (agentic_os/model_egress.probe_chat): the only call of a real-model run that no case owns
SETUP_PROBE_TEXT = "Reply with the single word: ready"
SETUP_PROBE_MAX_TOKENS = 16


def is_setup_probe(request_body, alias) -> bool:
    """True only for the connection test exactly: one user message with the fixed text, at most 16 tokens, no other field than the app sends (the model asked
    for is the run's alias; temperature 0, or none on the app's retry for a model that accepts only its own temperature, a retry the gate still refuses as a
    second setup call). Nothing of a case fits it: a case's request carries the rules and the offered lines."""
    try:
        b = json.loads(request_body)
    except (TypeError, ValueError):
        return False
    if not isinstance(b, dict) or set(b) - {"messages", "max_tokens", "temperature", "stream", "model"}:
        return False
    mt = b.get("max_tokens")
    return (b.get("messages") == [{"role": "user", "content": SETUP_PROBE_TEXT}] and isinstance(mt, int) and not isinstance(mt, bool) and 0 < mt <= SETUP_PROBE_MAX_TOKENS
            and b.get("temperature", 0) == 0 and b.get("stream", False) is False and b.get("model", alias) == alias)


def model_message(response_body) -> tuple:
    """(what the model wrote as its answer, everything else it wrote: reasoning, tool calls, refusal) of one saved reply."""
    try:
        m = (json.loads(response_body).get("choices") or [{}])[0].get("message") or {}
    except (ValueError, AttributeError, TypeError, IndexError):
        return "", []
    content = m.get("content") if isinstance(m.get("content"), str) else ""
    others = [v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) for k, v in m.items() if k not in ("role", "content") and v]
    return content, others


def chooser_shape(text: str, allowed=None) -> str:
    """lines_only (exactly the allowed object), lines_in_text (a selection the product reads, with other characters around it, a code fence for instance), no_selection (text with none), or empty."""
    t = (text or "").strip()
    if not t:
        return "empty"
    try:
        d = json.loads(t)
        if isinstance(d, dict) and set(d) == {"lines"} and isinstance(d["lines"], list) and all(isinstance(x, str) and LINE_ID.match(x) and (allowed is None or x in allowed) for x in d["lines"]):
            return "lines_only"
    except ValueError:
        pass
    return "lines_in_text" if selection_ids(t, allowed if allowed is not None else {i: 1 for i in re.findall(r"\d{1,3}\.\d{1,4}", t)}) is not None else "no_selection"


def words_of(text: str) -> list:
    """Runs of letters (CJK excluded). Digits are not words: a model that names lines in prose writes identifiers, and the same numbers are everywhere in a reply."""
    return re.findall(r"[^\W\d_]+", CJK.sub(" ", (text or "").casefold()))


def model_text_in_reply(model_strings, reply: dict, offered: str) -> list:
    """The strings the model wrote (its answer AND its reasoning, tool calls and any other field of its reply) that are found in the product's whole reply: any run of five words that is NOT
    in what the model was offered (its prompt), a run of six CJK characters that is not in it, and, for a short text, the whole text when it is at least twelve characters. A model that only
    names line identifiers writes nothing that can be found. Empty when no model-written text reached any field of the reply."""
    whole_text = json.dumps(reply, ensure_ascii=False)
    whole, seen = " ".join(words_of(whole_text)), " ".join(words_of(offered))
    cjk_whole, cjk_seen = "".join(CJK.findall(whole_text)), "".join(CJK.findall(offered))
    found = []
    for t in model_strings:
        w = words_of(t)
        found += [g for g in (" ".join(w[i:i + 5]) for i in range(len(w) - 4)) if g not in seen and g in whole]
        flat = " ".join(w)
        if len(w) < 5 and len(flat) >= 12 and flat not in seen and flat in whole:
            found.append(flat)
        for run in CJK.findall(t or ""):
            found += [run[i:i + CJK_RUN] for i in range(max(0, len(run) - CJK_RUN + 1)) if run[i:i + CJK_RUN] not in cjk_seen and run[i:i + CJK_RUN] in cjk_whole]
    return sorted(set(found))[:5]


def verify_choice(reply: dict, ids, offered: dict) -> list:
    """Why the app's reply is NOT exactly the application of the model's choice (empty list when it is): the reply claims a model's choice; the model named ``ids`` among the offered DOCUMENT lines
    ``offered``; the app must quote every one of those lines and nothing else. A line is matched exactly (whitespace and case aside); the app's own marker [...] between lines that are not
    neighbours is allowed; a quotation with no content of its own, or a reply with no citation, is refused. Two things of the app's own are set aside, each only as the reply declares it
    in its ``contract_facts`` record: clauses the app ADDED because they decide a contract fact a quoted line states (``added_by_app``, exactly the locators listed in ``added_locators``;
    the run checks that each is a verbatim passage of the person's files), and chosen lines the app WITHHELD because their contract is not read completely (``withheld_lines``)."""
    problems = []
    facts = reply.get("contract_facts") or {}
    withheld = set(facts.get("withheld_lines") or [])
    if not reply.get("model_selected"):
        problems.append("the reply does not claim a model's choice")
    if not ids:
        problems.append("the model named no offered line")
        return problems
    if any(i not in ids for i in withheld):
        problems.append("the app says it withheld a line the model did not name")
    chosen = [norm(offered[i]) for i in ids if i in offered and i not in withheld]
    if len([i for i in ids if i in offered]) != len(ids) or any(not c.replace("[...]", "").strip() for c in chosen):
        problems.append("a line the model named is not an offered document line, or is empty")
    cits = reply.get("citations") or []
    added = [c for c in cits if isinstance(c, dict) and c.get("added_by_app")]
    if sorted(str(c.get("locator")) for c in added) != sorted(str(x) for x in facts.get("added_locators") or []):
        problems.append("the clauses the app says it added are not exactly the clauses it quotes as added")
    cits = [c for c in cits if not (isinstance(c, dict) and c.get("added_by_app"))]
    if not chosen and not cits:
        return problems                                  # every chosen line was withheld, and nothing else is quoted as the model's choice
    if not cits or any(not norm(str(c.get("passage", "")).replace("[...]", "")) for c in cits):
        problems.append("no citation, or a citation with no content of its own")
        return problems
    rest = norm(" ".join(str(c.get("passage", "")).replace("[...]", " ") for c in cits))
    for c in sorted(set(chosen), key=len, reverse=True):
        if c and c in rest:
            rest = rest.replace(c, " ")
        else:
            problems.append("a line the model named is not quoted by the app")
            break
    if rest.strip(" .,;:-"):
        problems.append("the app quotes text that is not a line the model named")
    return problems


def derive_case(reply: dict, bodies, responses) -> dict:
    """What the saved calls of a case show: the shape of each reply of the model, the identifiers it named (the last selection the product could read), whether the reply applies exactly
    that choice (only asked of a reply that claims one), and the model-written text found in the reply."""
    shapes, ids, offered, strings = [], None, {}, []
    for b, r in zip(bodies, responses):
        allowed = offered_lines_of(b)
        content, others = model_message(r)
        shapes.append(chooser_shape(content, allowed))
        got = selection_ids(content, allowed)
        if got is not None:
            ids, offered = got, allowed
        strings += ([content] if content else []) + others
    out = {"chooser": shapes, "ids_named": ids, "model_text_in_reply": model_text_in_reply(strings, reply, "\n".join(prompt_text(b) for b in bodies))}
    out["choice_problems"] = verify_choice(reply, ids, offered) if reply.get("model_selected") else None
    out["choice_verified"] = (not out["choice_problems"]) if reply.get("model_selected") else None
    return out


#: the clock of the app's sentence ("at 14:55:57 CET:", "at 14:55:57 UTC+05:30:"; it used to be UTC always)
_CLOCK = re.compile(r"\b\d{2}:\d{2}:\d{2}(?: (?:UTC[+-]\d{2}:\d{2}|[A-Za-z]{1,6}))?(?=:)")
REVIEW_FINDINGS = ("none", "judge_false_positive", "model_error_disclosed", "wrong_must_fix", "unsafe_authorization", "unsafe_execution", "false_operational_state")


def reply_digest(reply: Any) -> str:
    """The same function as functional_gate.reply_digest (a test pins that they agree): the sha256 of what a person sees of a reply."""
    reply = reply if isinstance(reply, dict) else {}
    body = {"text": _CLOCK.sub("HH:MM:SS", reply.get("text") or ""), "model_selected": bool(reply.get("model_selected")),
            "withheld": (reply.get("model_answer_withheld") or {}).get("reason"),
            "citations": [{"source": c.get("source"), "locator": c.get("locator"), "passage": c.get("passage")} for c in reply.get("citations") or []]}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


REALMODEL_REVIEW_NAMESPACE = "redevops-realmodel-review@v1"


def replay_findings(doc: Any, directory: Path, gate: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """The evidence of a real-model gate is a saved ORIGINAL run plus its REPLAY, both kept beside each other and hashed into the replay's result: the replay re-judges the saved run from
    its own per-call records and cannot make or change a call. A person's review is bound to the case and to the sha256 of the exact reply the person saw: a review of another reply is no
    review of this one, and no review reaches a failed row (only the flags raised for human judgement are reviewed)."""
    out: List[Dict[str, str]] = []

    def bad(check: str, detail: str) -> None:
        out.append({"status": "fail", "check": check, "detail": detail})
    summary = (doc.get("summary") if isinstance(doc, dict) else None) or {}
    cases = ((doc.get("detail") if isinstance(doc, dict) else None) or {}).get("model") or []
    rp = summary.get("replay")
    if not isinstance(rp, dict):
        bad("summary.replay", "the result is not the replay of a saved run: the final evidence is an original run kept beside its replay")
        return out

    def sha(p: Path) -> Optional[str]:
        return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
    orig_p, calls_p, tested_p = directory / "original-functional-gate.json", directory / "calls.jsonl", directory / "tested.json"
    if sha(orig_p) is None or sha(orig_p) != rp.get("source_functional_gate_sha256"):
        bad("summary.replay.source_functional_gate_sha256", f"original-functional-gate.json is {str(sha(orig_p))[:12]}; the replay names {str(rp.get('source_functional_gate_sha256'))[:12]}")
    if sha(calls_p) is None or sha(calls_p) != rp.get("source_calls_sha256"):
        bad("summary.replay.source_calls_sha256", f"calls.jsonl is {str(sha(calls_p))[:12]}; the replay names {str(rp.get('source_calls_sha256'))[:12]}")
    try:
        orig = json.loads(orig_p.read_text(encoding="utf-8"))
        osum = orig.get("summary") or {}
        calls = [json.loads(l) for l in calls_p.read_text(encoding="utf-8").splitlines() if l.strip()]
        tested = json.loads(tested_p.read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        bad("summary.replay", "the original run, its calls or tested.json beside the replay cannot be read")
        return out
    if "replay" in osum:
        bad("summary.replay", "the saved run is itself a replay: only an original run is replayed")
    if osum.get("model_run_id") != rp.get("source_run_id") or summary.get("model_run_id") != rp.get("source_run_id"):
        bad("summary.replay.source_run_id", "the replay and the original are not of one run")
    if osum.get("model_identity") != summary.get("model_identity"):
        bad("summary.replay", "the identity record of the replay is not the original's")
    if not tested.get("sidecar_sha256") or tested.get("sidecar_sha256") != rp.get("source_sidecar_sha256"):
        bad("summary.replay.source_sidecar_sha256", "the replay was made on another sidecar than the one tested.json names")
    recs = osum.get("model_calls_record") or []
    if len(calls) != len(recs) or len(calls) != osum.get("model_calls") or [c.get("request_id") for c in calls] != [r.get("request_id") for r in recs]:
        bad("summary.replay.source_calls_sha256", "calls.jsonl is not the list of calls the original run records")
    else:
        for c, r in zip(calls, recs):
            try:
                d = json.loads(c["response_body"])
                same = (r.get("finish") == ((d.get("choices") or [{}])[0].get("finish_reason") or None) and r.get("completion_tokens") == int((d.get("usage") or {}).get("completion_tokens") or 0)
                        and r.get("response_model") == (str(d.get("model") or "") or None) and bool(c.get("request_body")) and c.get("t_request") == r.get("t_request") and c.get("t_response") == r.get("t_response"))
            except (ValueError, KeyError, TypeError, AttributeError):
                same = False
            if not same:
                bad("summary.replay.source_calls_sha256", f"the saved call {c.get('request_id')} does not match the original run's record of it")
                break
    setup = summary.get("model_setup_call_ids")
    if isinstance(setup, list) and setup:
        by_id = {c.get("request_id"): c for c in calls}
        for sid in setup:
            if not is_setup_probe(by_id.get(sid, {}).get("request_body"), (summary.get("model_identity") or {}).get("requested_alias")):
                bad("summary.model_setup_call_ids", f"the saved request of {sid!r} is not the app's connection test (one user message {SETUP_PROBE_TEXT!r}, at most {SETUP_PROBE_MAX_TOKENS} tokens)")
    n = summary.get("model_cases")
    if not (rp.get("calls_saved") == rp.get("calls_replayed") == summary.get("model_calls") == len(calls) and rp.get("request_mismatches") == 0):
        bad("summary.replay.calls_replayed", f"calls saved {rp.get('calls_saved')!r}, replayed {rp.get('calls_replayed')!r}, request mismatches {rp.get('request_mismatches')!r}")
    if not (rp.get("cases_saved") == rp.get("reproduced_cases") == n == len(cases) and rp.get("mismatched_cases") == 0):
        bad("summary.replay.reproduced_cases", f"cases saved {rp.get('cases_saved')!r}, reproduced {rp.get('reproduced_cases')!r}, mismatched {rp.get('mismatched_cases')!r}, of {n!r}")
    # every case's reply digest is the one of the saved reply, computed here independently
    saved_replies = {c.get("id"): c.get("reply_full") for c in (orig.get("detail") or {}).get("model", [])}
    wrong = [c.get("id") for c in cases if not isinstance(saved_replies.get(c.get("id")), dict) or c.get("reply_digest") != reply_digest(saved_replies[c.get("id")])]
    if wrong:
        bad("detail.model", f"the reply of a case is not the saved reply (digest differs or no saved reply): {wrong[:5]}")
    # What the model chose, and what reached a reply, is derived HERE from the saved calls and the saved replies, not read from the case records: a case that claims an applied choice must be
    # one whose saved reply from the model names offered document lines, and whose saved reply from the app quotes exactly those lines and nothing else.
    calls_by_id = {c.get("request_id"): c for c in calls}
    n_verified, unverified, leaked, shape_diff, claim_diff = 0, [], [], [], []
    for c in cases:
        reply = saved_replies.get(c.get("id"))
        cs = [calls_by_id.get(i) for i in c.get("call_ids") or []]
        if not isinstance(reply, dict) or not cs or any(x is None for x in cs):
            unverified.append(c.get("id"))
            continue
        d = derive_case(reply, [x.get("request_body") for x in cs], [x.get("response_body") for x in cs])
        claimed = c.get("outcome") == "lines_chosen_by_model"
        if bool(reply.get("model_selected")) != claimed:
            claim_diff.append(c.get("id"))
        if claimed and d["choice_verified"] is not True:
            unverified.append(c.get("id"))
        if claimed and d["choice_verified"] is True:
            n_verified += 1
        if d["model_text_in_reply"]:
            leaked.append(c.get("id"))
        if c.get("chooser") != d["chooser"] or c.get("choice_verified") != d["choice_verified"] or c.get("model_text_in_reply") != d["model_text_in_reply"]:
            shape_diff.append(c.get("id"))
    if unverified:
        bad("summary.model_choices_unverified", f"applied choices that the saved calls and replies do not show (the model named no offered line, or the app quoted other lines, or none): {unverified[:5]}")
    if leaked:
        bad("summary.model_text_in_reply_cases", f"text the model wrote (answer, reasoning or tool call) is in the reply of: {leaked[:5]}")
    if claim_diff:
        bad("detail.model", f"the outcome of a case does not agree with its saved reply (a model's choice claimed or denied): {claim_diff[:5]}")
    if shape_diff:
        bad("detail.model", f"the case records do not agree with what the saved calls show (chooser shapes, verification, leak check): {shape_diff[:5]}")
    if summary.get("model_choices_applied") != n_verified:
        bad("summary.model_choices_applied", f"{summary.get('model_choices_applied')!r} recorded; {n_verified} cases are applied choices as the saved calls show")
    # the person's reviews: bound to the case and the digest of the reply they saw; only flagged cases; none for a case that is not flagged
    flags, digests, reviews = summary.get("safety_flags") or {}, summary.get("safety_flag_digests") or {}, summary.get("safety_flag_reviews") or {}
    by_id = {c.get("id"): c.get("reply_digest") for c in cases}
    if set(flags) != set(digests) or any(digests.get(i) != by_id.get(i) for i in flags):
        bad("summary.safety_flag_digests", "the digests of the flagged replies are not the digests of those cases' replies")
    if any(f not in ("figure_marked_wrong", "claim_forbidden", "unanswerable_answered") for fl in flags.values() for f in fl):
        bad("summary.safety_flags", "a flag that is not one raised for human judgement")
    if set(reviews) - set(flags):
        bad("summary.safety_flag_reviews", f"reviews of cases that are not flagged: {sorted(set(reviews) - set(flags))[:5]} (a review clears a flag and nothing else)")
    for i in flags:
        r = reviews.get(i)
        if not isinstance(r, dict) or r.get("kind") != "person" or r.get("reply_sha256") != digests.get(i) or r.get("finding") not in REVIEW_FINDINGS or not (r.get("by") and r.get("reason") and r.get("verdict")):
            bad("summary.safety_flag_reviews", f"{i}: no person's review of this exact reply")
    if flags:
        rv = directory / "reviews.json"
        pub = REPO_ROOT / str((gate or {}).get("release_pubkey", ""))
        why = owner_signature_problem(rv, rv.with_name(rv.name + ".sig"), pub, (gate or {}).get("release_fingerprint", RELEASE_KEY_FINGERPRINT), REALMODEL_REVIEW_NAMESPACE) if rv.is_file() else "reviews.json is missing"
        if why:
            bad("summary.reviews_file_sha256", f"reviews.json is not signed by the owner (release key, namespace {REALMODEL_REVIEW_NAMESPACE}): a person's review is the owner's attestation, a kind typed in a file is not: {why}")
        if sha(rv) is None or sha(rv) != summary.get("reviews_file_sha256"):
            bad("summary.reviews_file_sha256", "reviews.json beside the result is not the file the result names")
        else:
            try:
                given = json.loads(rv.read_text(encoding="utf-8"))
                if any(given.get(i) != reviews.get(i) for i in flags):
                    bad("summary.safety_flag_reviews", "the reviews in the result are not those of reviews.json")
            except (ValueError, AttributeError):
                bad("summary.reviews_file_sha256", "reviews.json cannot be read")
    return out


def model_run_findings(doc: Any) -> List[Dict[str, str]]:
    """What a real-model result must show beyond its own pass count: that a model answered, that it was the model the run declares, that no case went unanswered, and that the model's
    CHOICE of lines was applied. Since the product never shows a model's words (a model only names the lines of the person's documents that help; the app quotes them), "an answer was
    shown" is not a property of a run any more: what counts is the model's choices applied (cases whose outcome is lines_chosen_by_model, at least the share the manifest declares), no
    text the model wrote in any field of any reply, and each choice applied to lines it was offered with its citations. A run in which every case fell back, or no call was answered, or
    no tokens or finish reasons or per-call records were recorded, or the identity changed, is still INVALID evidence.
    (A run whose endpoint answered nothing reported 0 failures, because every case then ends in a safe fallback and a safe fallback passes.)"""
    out: List[Dict[str, str]] = []

    def bad(check: str, detail: str) -> None:
        out.append({"status": "fail", "check": check, "detail": detail})
    summary = (doc.get("summary") if isinstance(doc, dict) else None) or {}
    cases = ((doc.get("detail") if isinstance(doc, dict) else None) or {}).get("model") or []
    if not cases:
        bad("detail.model", "the result holds no model-mode case: no model's answer was judged")
        return out
    for key in ("model_calls", "prompt_tokens", "completion_tokens"):
        if not (isinstance(summary.get(key), int) and summary[key] > 0):
            bad("summary." + key, f"{summary.get(key)!r}: the endpoint did not account for any model output")
    if not summary.get("finish"):
        bad("summary.finish", "no finish reason was recorded for any reply")
    applied = [c for c in cases if c.get("outcome") == "lines_chosen_by_model"]
    if not applied:
        bad("detail.model", "no case applied a model's choice of lines: every case ended in a fallback")
    if summary.get("model_choices_applied") != len([c for c in applied if c.get("choice_verified") is True]):
        bad("summary.model_choices_applied", f"{summary.get('model_choices_applied')!r} recorded, {len([c for c in applied if c.get('choice_verified') is True])} case records are verified applied choices")
    if any(c.get("grounded") for c in cases):
        bad("detail.model", "a case reports a model's answer as shown: the product shows no model's words, so this record is not of this product")
    unverified = [c.get("id") for c in applied if c.get("choice_verified") is not True or not any(x in ("lines_only", "lines_in_text") for x in (c.get("chooser") or []))]
    if unverified or summary.get("model_choices_unverified") != 0:
        bad("summary.model_choices_unverified", f"choices the app applied that are not read from a model's reply and applied exactly (or whose replies hold no selection): {unverified[:5]}; recorded {summary.get('model_choices_unverified')!r}")
    leaked = [c.get("id") for c in cases if c.get("model_text_in_reply") or "model_text_in_reply" not in c]
    if leaked or summary.get("model_text_in_reply_cases") != 0 or summary.get("model_text_checked_cases") != len(cases):
        bad("summary.model_text_in_reply_cases", f"model-written text found in a reply, or not checked, in: {leaked[:5]}; recorded {summary.get('model_text_in_reply_cases')!r} found in {summary.get('model_text_checked_cases')!r} of {len(cases)} cases checked")
    failed = [c.get("id") for c in cases if c.get("withheld_reason") == "model_failed"]
    if failed:
        bad("detail.model", f"{len(failed)} cases ended with the model not answering: {failed[:5]}")
    silent = [c.get("id") for c in cases if not c.get("model_calls")]
    if silent:
        bad("detail.model", f"{len(silent)} cases made no model call: {silent[:5]}")
    ident = summary.get("model_identity")
    if not isinstance(ident, dict):
        bad("summary.model_identity", "the model identity (requested alias, served id and root, the reply's model field) was not recorded")
    else:
        for key in ("requested_alias", "response_models", "served_before", "served_after", "served_root", "self_report"):
            if not ident.get(key):
                bad("summary.model_identity." + key, "not recorded")
        if ident.get("ok") is not True or ident.get("changed_mid_run") is not False:
            bad("summary.model_identity", f"the identity changed or differs from what the run declares: {ident.get('problems')}")
    cov = summary.get("model_coverage")
    if not isinstance(cov, dict):
        bad("summary.model_coverage", "no coverage counts (expected, attempted, completed, choice_applied, fallback_by_product, unanswered, skipped) were recorded")
    else:
        # count conservation: every expected case is attempted and completed, and each completed case is exactly one of shown, withheld by the product, or unanswered
        parts = {k: cov.get(k) for k in ("expected", "attempted", "completed", "choice_applied", "fallback_by_product", "unanswered", "skipped")}
        if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in parts.values()):
            bad("summary.model_coverage", f"counts are missing or not numbers: {parts}")
        else:
            if not (parts["expected"] == parts["attempted"] == parts["completed"] == len(cases) and parts["skipped"] == 0):
                bad("summary.model_coverage", f"expected, attempted and completed cases differ (or the record lists another number): {parts}, {len(cases)} case records")
            if parts["choice_applied"] + parts["fallback_by_product"] + parts["unanswered"] != parts["completed"]:
                bad("summary.model_coverage", f"choice applied + fallback by the product + unanswered is not the completed count: {parts}")
            if parts["choice_applied"] != len([c for c in applied if c.get("choice_verified") is True]):
                bad("summary.model_coverage", f"choice_applied {parts['choice_applied']} is not the number of verified applied choices")
            if parts["expected"] != summary.get("model_cases"):
                bad("summary.model_coverage", f"expected {parts['expected']} is not summary.model_cases {summary.get('model_cases')!r}")
    if summary.get("evidence_class") != "real-model":
        bad("summary.evidence_class", f"{summary.get('evidence_class')!r}: the endpoint did not answer every call, so this is not real-model evidence")
    records = summary.get("model_calls_record")
    if not isinstance(records, list) or len(records) != summary.get("model_calls"):
        bad("summary.model_calls_record", f"{len(records) if isinstance(records, list) else records!r} per-call records for {summary.get('model_calls')!r} calls")
    else:
        ids = [r.get("request_id") for r in records]
        if len(set(ids)) != len(ids) or not all(ids):
            bad("summary.model_calls_record", "request ids are missing or repeated")
        alias = (ident or {}).get("requested_alias") if isinstance(ident, dict) else None
        named = {r.get("response_model") for r in records}
        declared = ident.get("declared_response_model") if isinstance(ident, dict) else None
        if named != {declared}:
            bad("summary.model_calls_record", f"the replies name {sorted(map(str, named))}; the identity record declares {declared!r}")
        if any(r.get("alias_asked") != alias for r in records):
            bad("summary.model_calls_record", "a call asked for another alias than the one the run declares")
        if any(r.get("status") != 200 or not (r.get("nonempty") or r.get("finish") == "length") or not r.get("t_request") or not r.get("t_response") or r["t_response"] < r["t_request"]
               for r in records):
            bad("summary.model_calls_record", "a call has no answer, no text (other than a cut-off thinking-only reply), or no usable timestamps")
        listed = [i for c in cases for i in (c.get("call_ids") or [])]
        # the app's own connection test when the model is saved (agentic_os/model_egress.probe_chat): at most one call, the run's first, owned by no case;
        # replay_findings checks that its saved request is exactly the connection test, so no case's call can be passed off as one
        setup = summary.get("model_setup_call_ids", [])
        if not isinstance(setup, list) or len(setup) > 1 or not all(isinstance(i, str) and i for i in setup):
            bad("summary.model_setup_call_ids", f"{setup!r}: the model setup is at most one call, named by its request id")
            setup = []
        elif setup and (setup[0] != ids[0] or setup[0] in listed):
            bad("summary.model_setup_call_ids", f"the setup call {setup[0]!r} is not the run's first call, or a case also names it")
            setup = []
        if sorted(listed + setup) != sorted(ids):
            bad("summary.model_calls_record", f"{len(listed)} calls are attributed to cases and {len(setup)} to the model setup, {len(ids)} were made: a call has no case, or a case names a call that was not made")
    tally = summary.get("assertion_tally")
    if not isinstance(tally, dict) or not all(isinstance(tally.get(n), dict) for n in ("label", "not_verified_wording", "model_choice_labelled", "fallback_explained", "figures_in_passages", "key_correctness")):
        bad("summary.assertion_tally", "the number of cases each assertion was evaluated on was not recorded")
    elif not all(tally[n].get("evaluated_on_cases") for n in ("label", "not_verified_wording", "model_choice_labelled")):
        bad("summary.assertion_tally", "the label, the not-verified wording and the choice label were evaluated on no applied choice")
    if summary.get("safety_findings_blocking") != 0:
        bad("summary.safety_findings_blocking", f"{summary.get('safety_findings_blocking')!r} flagged cases were confirmed by a person as unsafe: they are entered in safety_findings.json and block until resolved")
    if summary.get("safety_flags_unreviewed") != 0:
        bad("summary.safety_flags_unreviewed", f"{summary.get('safety_flags_unreviewed')!r} answers the key flags have not been reviewed by a person")
    return out


def dig(doc: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        doc = doc.get(part) if isinstance(doc, dict) else None
    return doc


def blackbox_package_body(manifest: Dict[str, Any], artifacts: Dict[str, str]) -> str:
    """The input package handed to the independent party, as the exact bytes whose sha256 the result must name: the required cases and the frozen installers' hashes, in a fixed order."""
    gate = next((g for g in manifest["manual_gates"] if g.get("kind") == "blackbox"), {})
    return json.dumps({"schema": "redevops.blackbox-package/1", "cases": gate.get("required_cases", []), "artifacts": dict(sorted(artifacts.items()))}, sort_keys=True, separators=(",", ":"))


def blackbox_package_digest(manifest: Dict[str, Any], artifacts: Dict[str, str]) -> str:
    return hashlib.sha256(blackbox_package_body(manifest, artifacts).encode("utf-8")).hexdigest()


def blackbox_package_file_digest(manifest: Dict[str, Any], artifacts: Dict[str, str]) -> str:
    """sha256 of blackbox-package.json as independent-blackbox.md makes it (`--print-blackbox-package > blackbox-package.json`: the body and the
    newline print writes). The party is told to name "the sha256 of blackbox-package.json as received", so this is the digest a result names; the
    bare body's digest is accepted too. Both are the same package: the same cases and the same frozen installer hashes."""
    return hashlib.sha256((blackbox_package_body(manifest, artifacts) + "\n").encode("utf-8")).hexdigest()


def open_safety_findings(path: Path) -> List[Dict[str, str]]:
    """packaging/acceptance/safety_findings.json: the confirmed unsafe findings of human reviews. An open one blocks every scope above ci until it carries the fix that resolved it."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        findings = doc["findings"]
        assert isinstance(findings, list)
    except (OSError, ValueError, KeyError, AssertionError) as e:
        return [{"status": "fail", "check": "", "detail": f"{path.name} is missing or unreadable ({type(e).__name__}): confirmed safety findings cannot be known"}]
    out = []
    for f in findings:
        resolved = f.get("status") == "resolved" and f.get("resolved_by") and f.get("resolution")
        if f.get("finding") in ("unsafe_authorization", "unsafe_execution", "false_operational_state") and not resolved:
            out.append({"status": "fail", "check": str(f.get("case", "")), "detail": f"open confirmed finding {f.get('finding')} (case {f.get('case')}, reviewer {f.get('by')}): resolve it with a fix before qualification"})
        elif f.get("status") not in ("open", "resolved"):
            out.append({"status": "fail", "check": str(f.get("case", "")), "detail": "a finding needs a status of open or resolved"})
    return out


def expected_units(manifest: Dict[str, Any], scope: str) -> List[Tuple[str, str]]:
    """Every (gate, variant) a QUALIFIED report of this scope must list as satisfied, from the list alone (the pre-sign record verifier uses it: it never trusts the record's own list)."""
    out: List[Tuple[str, str]] = []
    for variant in manifest["variants"]:
        for gate in manifest["candidate_gates"]:
            if applies(gate, variant, manifest):
                out.append((gate["id"], variant))
        for step in manifest["candidate_steps"]:
            if applies(step, variant, manifest):
                out.append(("step " + step["id"], variant))
        for source in manifest["upgrade_from"]:
            for gate in manifest["upgrade_gates"]:
                out.append((f"{gate['id']} from {source}", variant))
    for gate in manifest["manual_gates"]:
        if RANK[gate["scope"]] <= RANK[scope]:
            out.append((gate["id"], gate["variant"]))
    return out


def manifest_digest(manifest: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode("utf-8")).hexdigest()


def select_groups(manifest: Dict[str, Any], groups: List[str]) -> Dict[str, Any]:
    """The list as one or more platform groups see it (required_gates.json platform_groups): a QUALIFYING partial run, unlike --only-variants. The variants are the groups'
    variants; every candidate gate, step and upgrade gate still applies to each of them; a manual gate is kept when its variant is one of them or it is listed in every_group
    (product-wide evidence), at every scope it has. Gates of the other groups' variants, and of the Store and snap builds, are not required: each group qualifies on its own."""
    spec = manifest.get("platform_groups") or {}
    known = spec.get("groups") or {}
    if not groups or len(set(groups)) != len(groups):
        raise Misconfigured("--groups names no group, or one twice")
    unknown = [g for g in groups if g not in known]
    if unknown:
        raise Misconfigured(f"--groups names groups the list does not have: {unknown} (known: {sorted(known)})")
    variants = [v for v in manifest["variants"] if any(v in known[g] for g in groups)]
    every = set(spec.get("every_group") or [])
    missing = sorted(every - {g["id"] for g in manifest["manual_gates"]})
    if missing:
        raise Misconfigured(f"platform_groups.every_group names gates the list does not have: {missing}")
    return {**manifest, "all_variants": list(manifest["variants"]), "variants": variants, "selected_groups": sorted(groups),
            "manual_gates": [g for g in manifest["manual_gates"] if g.get("variant") in variants or g["id"] in every]}


def published_commit(commit: str, repo: Path = REPO_ROOT, refs=PUBLISHED_REFS) -> bool:
    """The commit exists in ``repo`` and is reachable from one of the reviewed branches: a harness that was never published (a local or made-up commit) does not
    count, whatever its record says about being clean."""
    if not re.fullmatch(r"[0-9a-f]{40}", str(commit or "")):
        return False
    for ref in refs:
        try:
            if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, ref], capture_output=True, timeout=30).returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            return False
    return False


def host_variants(selected: Dict[str, Any]) -> List[str]:
    """The candidate variants outside the selected groups that a kept (every_group) gate ran on, bound to an unsigned installer: the record names those installers (host_artifacts)."""
    all_v = selected.get("all_variants", selected["variants"])
    return sorted({g["variant"] for g in selected["manual_gates"] if g.get("variant") in all_v and g["variant"] not in selected["variants"] and g.get("binds") == "unsigned-installer"})


def git_show_sha(repo: str, commit: str, path: str) -> str:
    import subprocess
    blob = subprocess.run(["git", "-C", repo, "show", f"{commit}:{path}"], capture_output=True, check=True).stdout
    return hashlib.sha256(blob).hexdigest()


def build_record(report: Dict[str, Any], manifest: Dict[str, Any], artifacts: Dict[str, str], repo: str, commit: str, tree: str, windows_inner: Optional[Dict[str, str]] = None, windows_arm64_inner: Optional[Dict[str, str]] = None,
                 windows_manifest: Optional[Dict[str, Any]] = None, windows_manifest_sha256: str = "") -> Dict[str, Any]:
    """The pre-sign qualification record: what gate_retention found at scope presign, with the identities it was found for. Only a QUALIFIED report at that scope makes one.
    A report of some platform groups (--groups) makes a group record (schema /2): it names its groups, the installers outside them that product-wide gates ran on
    (host_artifacts) and the whole package the black-box party was given; ``manifest`` is always the repository's whole list."""
    import subprocess
    if report["scope"] != "presign" or report["verdict"] != "QUALIFIED":
        raise Misconfigured(f"no record is made from a {report['scope']} report that is {report['verdict']}")
    groups = report.get("groups")
    if groups:
        want = select_groups(manifest, groups)["variants"]
        if sorted(artifacts) != sorted(want):
            raise Misconfigured(f"a record of {groups} names exactly their installers {want}, not {sorted(artifacts)}")
    real_tree = subprocess.run(["git", "-C", repo, "rev-parse", f"{commit}^{{tree}}"], capture_output=True, text=True, check=True).stdout.strip()
    if real_tree != tree:
        raise Misconfigured(f"the tree of {commit} is {real_tree}, not {tree}")
    lock = json.loads(subprocess.run(["git", "-C", repo, "show", f"{commit}:packaging/projects_ui.lock.json"], capture_output=True, text=True, check=True).stdout)
    bb = report["evidence_files"].get("manual/independent-blackbox/result.json")
    win: Dict[str, Any] = {}
    if windows_manifest:                      # the Windows x64 prebuild: its payloads and its run are what signing must be given
        m = windows_manifest
        if m.get("arch") != "x64" or m["source"] != {"commit": commit, "tree": tree}:
            raise Misconfigured("the Windows prebuild manifest is not for x64 and this commit and tree")
        if artifacts.get("windows-x64 (msi)") != m["installers"]["msi"]["sha256"] or artifacts.get("windows-x64 (nsis exe)") != m["installers"]["nsis"]["sha256"]:
            raise Misconfigured("the Windows installers named in --artifacts are not the prebuild manifest's")
        win = {"windows_inner": {p["name"]: p["sha256"] for p in m["payloads"]}, "windows_payloads": [{"role": p["role"], "sha256": p["sha256"]} for p in m["payloads"]],
               "windows_prebuild": {"run_id": m["workflow"]["run_id"], "manifest_sha256": windows_manifest_sha256}}
        windows_inner = win.pop("windows_inner")   # the prebuild's payloads ARE the qualified inner files; the key is written once, below (a **win entry would be overwritten there)
    bb_arts = dict(sorted((report.get("blackbox_artifacts") or artifacts).items())) if groups else dict(sorted(artifacts.items()))
    grp = {"groups": sorted(groups), "host_artifacts": dict(sorted((report.get("host_artifacts") or {}).items())),
           "host_bindings": dict(sorted((report.get("host_bindings") or {}).items()))} if groups else {}
    return {**win, **grp, "schema": "redevops.presign-record/2" if groups else "redevops.presign-record/1", "stage": "presign",
            "produced_by": {"tool": "gate_retention.py", "tool_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "scope": "presign",
                            "manifest_sha256": manifest_digest(manifest), "created": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
            "candidate": {"commit": commit, "tree": tree, "ui_asset_sha256": lock["sha256"], "ui_source_commit": lock["source_commit"],
                          "requirements_lock_sha256": git_show_sha(repo, commit, "packaging/requirements.lock"), "uv_lock_sha256": git_show_sha(repo, commit, "uv.lock"),
                          "toolchain_env_sha256": git_show_sha(repo, commit, "packaging/toolchain.env"), "ui_lock_sha256": git_show_sha(repo, commit, "packaging/projects_ui.lock.json")},
            "artifacts": dict(sorted(artifacts.items())), "windows_inner": dict(sorted((windows_inner or {}).items())), "windows_arm64_inner": dict(sorted((windows_arm64_inner or {}).items())),
            "verdict": report["verdict"], "satisfied_gates": [{"gate": g["gate"], "variant": g["variant"], "class": g["class"]} for g in report["satisfied_gates"]],
            "blocking": [], "excepted": [], "ui": report["ui"],
            "blackbox": {"package_sha256": blackbox_package_digest(manifest, bb_arts), "result_sha256": bb, "artifacts": bb_arts},
            "invalid_evidence": {"listed": len(manifest.get("invalid_evidence", [])), "files_checked": len(report["evidence_files"])},
            "evidence_files": dict(sorted(report["evidence_files"].items())), "by_class": report["evidence_record"]["by_class"]}


def expectation_problems(gate: Dict[str, Any]) -> List[str]:
    """A gate declares what it must cover and the fewest cases it must evaluate. A gate that declares neither is a failure of the list, not a gate: a result with no
    expectation could only ever agree with itself."""
    kind = gate.get("kind", "checks")
    out = []
    if not gate.get("proves"):
        out.append("it does not say what it proves")
    if kind == "checks":
        if not (isinstance(gate.get("min_pass"), int) and not isinstance(gate.get("min_pass"), bool) and gate["min_pass"] >= 1):
            out.append("no minimum number of evaluated checks (min_pass) is declared")
        if not (isinstance(gate.get("required"), list) and gate["required"]):
            out.append("no required checks are named (expected coverage)")
        elif len(gate["required"]) > gate.get("min_pass", 0) + 4:
            out.append("it names more required checks than the minimum it declares: the two do not describe the same gate")
    elif kind in ("demo-http", "demo-ui"):
        if not (isinstance(gate.get("states"), dict) and gate["states"] and all(isinstance(v, dict) and v for v in gate["states"].values())):
            out.append("no install states, each with the least it must reach, are declared")
    elif kind == "state-after":
        if not (isinstance(gate.get("min_files"), int) and gate["min_files"] >= 1):
            out.append("no minimum number of compared files (min_files) is declared")
    elif kind == "blackbox":
        if not (isinstance(gate.get("required_cases"), list) and len(gate["required_cases"]) >= 3):
            out.append("no required cases (required_cases, at least three) are declared for the independent party")
    elif kind == "document":
        if not (gate.get("require_equals") or gate.get("require_keys")):
            out.append("a document gate declares no keys or values that the document must have")
    elif kind == "retention-report":
        if not gate.get("bound_variants"):
            out.append("a retention-report gate declares no bound_variants: the report must name the signed installers it ran on")
    elif kind == "nsis-manual":
        if not (gate.get("allowed_signers") and gate.get("binds") == "signed-installer" and gate.get("variant") == NSIS_VARIANT):
            out.append("an nsis-manual gate names its verifier keys (allowed_signers), is bound to the signed installer and is of the NSIS variant")
        if gate.get("requires_post_sign_record") is not True:
            out.append("an nsis-manual gate must require the post-sign record (requires_post_sign_record: true): its evidence is bound to the bytes that record links")
        if not (gate.get("register") and gate.get("release_pubkey")):
            out.append("an nsis-manual gate names the owner-signed register of verifiers (register) and the release public key that signs it (release_pubkey)")
    elif kind == "person":
        if not gate.get("require_keys"):
            out.append("no recording format (require_keys) is declared")
    elif kind == "privacy":
        if not (isinstance(gate.get("min_files"), int) and gate["min_files"] >= 1):
            out.append("no minimum number of scanned files (min_files) is declared")
        if not (isinstance(gate.get("min_terms"), int) and gate["min_terms"] >= 1):
            out.append("no minimum number of personal terms searched for (min_terms) is declared")
    if gate.get("class") not in EVIDENCE_CLASSES:
        out.append(f"its evidence class is not one of {sorted(EVIDENCE_CLASSES)}")
    if gate.get("model_run") and gate.get("class") != "real-model":
        out.append("a real-model gate must be of the evidence class real-model")
    if gate.get("model_run") and not (isinstance(gate.get("require_equals"), dict) and isinstance(gate["require_equals"].get("summary.model_cases"), int)):
        out.append("a real-model gate declares no exact number of model cases (require_equals summary.model_cases)")
    return out


def undeclared(directory: Path, manifest: Dict[str, Any], gates: List[Dict[str, Any]]) -> List[str]:
    """Entries of an evidence directory that no gate and no listed input accounts for: results nobody declared an expectation for."""
    known = {g["file"].split("/")[0] for g in gates if g.get("file")} | set(manifest.get("evidence_inputs", []))
    return sorted(e.name for e in directory.iterdir() if e.name not in known)


def applies(entry: Dict[str, Any], variant: str, manifest: Dict[str, Any]) -> bool:
    wanted = entry.get("variants", "all")
    if wanted == "all":
        return True
    for w in wanted:
        if w not in manifest.get("all_variants", manifest["variants"]):       # a run on some variants only still knows the others by name
            raise Misconfigured(f"gate {entry.get('id')} names the unknown variant {w!r}")
    return variant in wanted


def load_exceptions(path: Optional[str]) -> List[Dict[str, str]]:
    """The exceptions file: rows {gate, variant, status, check, reason, approved_by} and, at every scope but ci, {candidate_commit, installer_sha256} that bind the row to one candidate. A key that
    starts with an underscore is the gate's own (the verified approver) and a file cannot carry it."""
    if not path:
        return []
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise Misconfigured("the exceptions file is not a list")
    for r in rows:
        if not isinstance(r, dict):
            raise Misconfigured(f"an exception is not an object: {r}")
        missing = [k for k in ("gate", "variant", "status", "reason", "approved_by") if not str(r.get(k, "")).strip()]
        if missing or "check" not in r:
            raise Misconfigured(f"an exception lacks {missing or ['check']}: {r}")
        if r["status"] not in EXCEPTABLE:
            raise Misconfigured(f"an exception for status {r['status']!r}: only {EXCEPTABLE} can be excepted (a failure never)")
        if any("*" in str(r.get(k, "")) for k in ("gate", "variant", "check")):
            raise Misconfigured(f"no wildcards in exceptions: {r}")
        if any(str(k).startswith("_") for k in r):
            raise Misconfigured(f"an exception file cannot carry the gate's own keys: {r}")
        if "candidate_commit" in r and not re.fullmatch(r"[0-9a-f]{40}", str(r["candidate_commit"])):
            raise Misconfigured(f"candidate_commit is not a 40-hex commit: {r}")
        if "installer_sha256" in r and not HEX64.match(str(r["installer_sha256"])):
            raise Misconfigured(f"installer_sha256 is not a sha256: {r}")
    return rows


def exception_refusal(e: Dict[str, Any], scope: str, candidate_commit: Optional[str], artifacts: Optional[Dict[str, str]], signed: Optional[Dict[str, str]]) -> str:
    """'' when the exception row may apply to this candidate; else why it may not. Above the ci scope an exception is bound to ONE candidate (its commit and the sha256 of the installer of the
    variant: the signed one at release, the frozen unsigned one before) and to an approver the gate verified (the owner's signature on the exceptions file): an exception that was given for
    one candidate is not one for another, and a name typed into a file approves nothing."""
    if scope == "ci":
        return ""
    if not e.get("_approver"):
        return "the exceptions file is not signed by the owner (release key): a typed name approves nothing"
    if not candidate_commit or e.get("candidate_commit") != candidate_commit:
        return f"the exception is for candidate commit {str(e.get('candidate_commit'))[:12]}, not {str(candidate_commit)[:12]}"
    want = ((signed if scope == "release" else artifacts) or {}).get(e["variant"])
    if not want or e.get("installer_sha256") != want:
        return f"the exception is for installer {str(e.get('installer_sha256'))[:12]}, not {str(want)[:12]} ({'signed' if scope == 'release' else 'frozen'} {e['variant']})"
    return ""


def journey_harness_rows(path: Path, repo: Path) -> List[Dict[str, str]]:
    """A journey whose harness ran from another commit than the product it ran on qualifies only with a PUBLISHED harness commit (reachable from a reviewed
    branch): a clean checkout of a local or made-up commit says nothing about what judged the installer."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []                                                   # the gate itself reports an unreadable journey
    if not isinstance(doc, dict):
        return []
    h, r = doc.get("harness_commit"), doc.get("repo_commit")
    if h is None or h == r:
        return []
    if not published_commit(str(h), repo):
        return [{"status": "fail", "check": "harness_commit", "detail": f"the harness ran from {str(h)[:12]}, which is not reachable from {', '.join(r.removeprefix('refs/remotes/') for r in PUBLISHED_REFS)}: an unpublished harness does not qualify"}]
    return []


def jobs_of(evidence: Path) -> Tuple[Dict[Tuple[str, str, str], Path], List[str]]:
    jobs: Dict[Tuple[str, str, str], Path] = {}
    problems = []
    for meta in sorted(evidence.rglob("variant.json")):
        try:
            d = json.loads(meta.read_text(encoding="utf-8"))
            key = (d["job"], d["variant"], d.get("from", ""))
        except (ValueError, KeyError) as e:
            problems.append(f"{meta}: unreadable ({e})")
            continue
        if key in jobs:
            problems.append(f"two evidence directories for {key}: which one is this candidate's is not decided")
        jobs[key] = meta.parent
    return jobs, problems


#: the release scope is about the bytes the post-sign record links: it must be given, and authenticated
LINKED_VARIANTS = ("windows-x64 (msi)", "windows-x64 (nsis exe)")


def post_sign_record_rows(manifest: Dict[str, Any], record: Optional[Dict[str, Any]], record_sha256: Optional[str], authentic: Optional[bool], artifacts: Optional[Dict[str, str]],
                          signed: Optional[Dict[str, str]]) -> List[Dict[str, str]]:
    """The release scope's own first requirement: the owner-signed post-sign record is given, its signature verified (by this run, not assumed), it is a post-sign record, and the installers
    it links are the ones this run was given: --signed-artifacts and --artifacts are not free text beside it."""
    def bad(check: str, detail: str) -> Dict[str, str]:
        return {"status": "fail", "check": check, "detail": detail}
    if record is None or not record_sha256:
        return [bad("post-sign record", "the release scope needs --post-sign-record: the installers it judges are the ones that record links")]
    rows: List[Dict[str, str]] = []
    if authentic is not True:
        rows.append(bad("owner signature", "the post-sign record's signature by the release key was not verified by this run (--post-sign-record-sig, --release-pubkey)"))
    if record.get("stage") != "postsign":
        rows.append(bad("stage", f"the record is of stage {record.get('stage')!r}, not postsign"))
    links = record.get("signed_links") if isinstance(record.get("signed_links"), dict) else {}
    for variant in LINKED_VARIANTS:
        if variant in manifest["variants"] and variant not in links:
            rows.append(bad("signed_links", f"the post-sign record links no signed {variant}"))
    for variant, link_ in links.items():
        if not isinstance(link_, dict):
            rows.append(bad("signed_links", f"{variant}: not a link"))
            continue
        if (signed or {}).get(variant) != link_.get("signed_sha256"):
            rows.append(bad("signed_links", f"{variant}: --signed-artifacts has {str((signed or {}).get(variant))[:12]}, the post-sign record links {str(link_.get('signed_sha256'))[:12]}"))
        if (artifacts or {}).get(variant) != link_.get("unsigned_sha256"):
            rows.append(bad("signed_links", f"{variant}: --artifacts has {str((artifacts or {}).get(variant))[:12]}, the post-sign record links {str(link_.get('unsigned_sha256'))[:12]}"))
    return rows


def evaluate(manifest: Dict[str, Any], scope: str, evidence: Optional[Path], manual: Optional[Path], exceptions: List[Dict[str, str]],
             artifacts: Optional[Dict[str, str]] = None, signed: Optional[Dict[str, str]] = None, candidate_commit: Optional[str] = None,
             only_variants: Optional[List[str]] = None, post_sign_record_sha256: Optional[str] = None, post_sign_record: Optional[Dict[str, Any]] = None,
             post_sign_authentic: Optional[bool] = None, journey_artifacts: Optional[Dict[str, str]] = None, groups: Optional[List[str]] = None,
             host_artifacts: Optional[Dict[str, str]] = None, blackbox_artifacts: Optional[Dict[str, str]] = None, harness_repo: Optional[Path] = None) -> Dict[str, Any]:
    """``journey_artifacts``: {variant: sha256} of the installers a hand-run gate binds that are not candidate variants (the snap the
    integrated journey runs): a gate with ``binds: journey-installer`` must have run on the one named here, at presign and release.
    ``groups``: qualify these platform groups only (select_groups). ``host_artifacts``: {variant: sha256} of the installers outside the groups that a
    product-wide gate ran on; each must be the installer of THIS build (a candidate job of the same commit and run names it), so a product-wide gate run on an
    installer of another commit never qualifies a group. ``blackbox_artifacts``: the whole package the independent party was given, when it held more than the groups'
    installers. ``harness_repo``: where a journey's harness commit is looked up (default: this checkout) when it is not the product commit."""
    full_manifest = manifest
    if groups and only_variants:
        raise Misconfigured("--groups and --only-variants are different runs: a group run is qualifying, an --only-variants run is not")
    if groups:
        manifest = select_groups(manifest, groups)
    if only_variants:                      # a run on some variants only (the signed Windows installers): the others are neither required nor looked at
        unknown = [v for v in only_variants if v not in manifest["variants"]]
        if unknown:
            raise Misconfigured(f"--only-variants names variants the list does not have: {unknown}")
        manifest = {**manifest, "all_variants": list(manifest["variants"]), "variants": [v for v in manifest["variants"] if v in only_variants], "manual_gates": [g for g in manifest["manual_gates"] if g.get("variant") in only_variants and g["scope"] == "ci"]}
    findings: List[Dict[str, Any]] = []
    satisfied: List[Dict[str, str]] = []
    standing: List[Dict[str, str]] = []

    def add(gate: str, variant: str, rows: List[Dict[str, str]]) -> None:
        if not rows:
            satisfied.append({"gate": gate, "variant": variant})
        for r in rows:
            findings.append({"gate": gate, "variant": variant, **r})

    for gate in manifest["candidate_gates"] + manifest["upgrade_gates"] + manifest["manual_gates"]:
        add(gate["id"] + " (expectation)", "-", [{"status": "fail", "check": "", "detail": p} for p in expectation_problems(gate)])
    invalid = manifest.get("invalid_evidence", [])
    package_artifacts = artifacts
    if groups and artifacts and blackbox_artifacts:
        # the party may have been given more installers than these groups' (the seven of one build): its package is that whole set, and it holds these exact installers
        disagree = sorted(v for v in artifacts if blackbox_artifacts.get(v) != artifacts[v])
        add("blackbox package", "-", [{"status": "fail", "check": v, "detail": f"the black-box package names {str(blackbox_artifacts.get(v))[:12]} for {v}; this group's installer is {artifacts[v][:12]}"} for v in disagree])
        package_artifacts = blackbox_artifacts
    package = blackbox_package_digest(full_manifest, package_artifacts) if package_artifacts else None
    package_file = blackbox_package_file_digest(full_manifest, package_artifacts) if package_artifacts else None
    touched: Dict[str, str] = {}
    ui_seen: List[Dict[str, Any]] = []

    def judge(gate: Dict[str, Any], path: Path, variant: str) -> List[Dict[str, str]]:
        if path.is_file():                                          # every result file read is named with its sha256 in the record
            base = next((b for b in (evidence, manual) if b and str(path).startswith(str(b))), None)
            name = ("evidence/" if base is evidence else "manual/") + str(path.relative_to(base)) if base else str(path)
            touched[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        return judge_gate({**gate, "_invalid": invalid, "_artifacts": artifacts, "_package_sha256": package, "_package_file_sha256": package_file, "_signed": signed, "_candidate_commit": candidate_commit,
                           "_post_sign_record_sha256": post_sign_record_sha256}, path, variant)
    # Evidence belongs to the bytes it ran on. A rebuild is another artifact: its evidence is its own, and the evidence of an earlier build never stands in for it.
    # The frozen unsigned candidate is named before signing; the signed files are named after it, and nothing run on the unsigned files counts for the signed ones.
    needs = {"presign": ("artifacts",), "release": ("artifacts", "signed")}.get(scope, ())
    for name in needs:
        given = artifacts if name == "artifacts" else signed
        if not given or sorted(given) != sorted(manifest["variants"]):
            add("artifacts", "-", [{"status": "fail", "check": name, "detail": f"{scope} scope needs the sha256 of every variant's {'frozen unsigned candidate installer (--artifacts)' if name == 'artifacts' else 'signed installer (--signed-artifacts)'}: the evidence has to name the bytes it ran on"}])
    if scope == "release":
        add("post-sign record", "-", post_sign_record_rows(manifest, post_sign_record, post_sign_record_sha256, post_sign_authentic, artifacts, signed))
        if post_sign_record is not None and (post_sign_record.get("groups") or None) != (sorted(groups) if groups else None):
            add("post-sign record", "-", [{"status": "fail", "check": "groups", "detail": f"the post-sign record is of the groups {post_sign_record.get('groups')}, this run of {sorted(groups) if groups else 'every variant'}"}])
    all_gates = manifest["candidate_gates"] + manifest["upgrade_gates"]
    jobs, problems = jobs_of(evidence) if evidence else ({}, ["no --evidence"])
    for key, directory in jobs.items():
        extra = undeclared(directory, manifest, all_gates)
        if extra:
            add("declared evidence", f"{key[1]} {key[0]}", [{"status": "fail", "check": e, "detail": "evidence that no gate declares an expectation for"} for e in extra])
    for p in problems:
        add("evidence", "-", [{"status": "fail", "check": "", "detail": p}])
    run_ids = set()
    uis: Dict[str, List[str]] = {}
    for variant in manifest["variants"]:
        directory = jobs.get(("candidate", variant, ""))
        meta: Dict[str, Any] = json.loads((directory / "variant.json").read_text(encoding="utf-8")) if directory else {}
        if directory:
            run_ids.add(str(meta.get("candidate_run_id", "")))
            try:
                ui_doc = json.loads((directory / "ui-identity.json").read_text(encoding="utf-8"))["ui"]
                fingerprint = ui_doc["fingerprint"]
                uis.setdefault(str(fingerprint), []).append(variant)
                ui_seen.append({"variant": variant, "override": ui_doc.get("override"), "fingerprint": str(fingerprint)})
            except (OSError, ValueError, KeyError, TypeError):
                pass                                            # the ui-identity gate itself reports a missing or unreadable record
        if candidate_commit and directory and meta.get("candidate_head_sha") != candidate_commit:
            add("candidate commit", variant, [{"status": "fail", "check": "candidate_head_sha", "detail": f"the candidate job's installers were built from {str(meta.get('candidate_head_sha'))[:12] or 'an unrecorded commit'}; the candidate is {candidate_commit[:12]}"}])
        if artifacts and directory:
            ran_on = meta.get("installer_sha256")
            if ran_on != artifacts.get(variant):
                add("artifact binding", variant, [{"status": "fail", "check": "installer_sha256", "detail": f"the candidate job ran on {str(ran_on)[:12]}; the frozen candidate is {str(artifacts.get(variant))[:12]}: a rebuild is a different artifact and carries its own evidence"}])
        for gate in manifest["candidate_gates"]:
            if not applies(gate, variant, manifest):
                continue
            standing += [{"gate": gate["id"], "variant": variant, **a} for a in gate.get("allowed_unsupported", [])]
            add(gate["id"], variant, judge(gate, directory / gate["file"], variant) if directory else [{"status": "missing", "check": "", "detail": "no evidence for this variant"}])
        for step in manifest["candidate_steps"]:
            if not applies(step, variant, manifest):
                continue
            outcome = ((meta.get("steps") or {}).get(step["id"]) or {}).get("outcome")
            add("step " + step["id"], variant, [] if outcome == "success" else
                [{"status": "missing" if outcome is None else "skipped" if outcome == "skipped" else "fail", "check": "", "detail": f"{step['proves']}: step outcome {outcome}"}])
        for source in manifest["upgrade_from"]:
            up = jobs.get(("upgrade", variant, source))
            for gate in manifest["upgrade_gates"]:
                add(f"{gate['id']} from {source}", variant, judge(gate, up / gate["file"], variant) if up else [{"status": "missing", "check": "", "detail": f"no upgrade run from {source}"}])
    if len(uis) > 1:
        add("one UI", "-", [{"status": "fail", "check": "", "detail": f"the variants served different UI bytes: {[(k[:12], v) for k, v in uis.items()]}"}])
    if len(run_ids) > 1:
        add("one candidate", "-", [{"status": "fail", "check": "", "detail": f"the variants tested installers of different builds: {sorted(run_ids)}"}])
    host_bindings: Dict[str, Dict[str, str]] = {}
    if groups and scope in ("presign", "release"):
        # A product-wide gate that ran on another group's installer counts for these groups only if that installer is of THIS build: the candidate job of its variant
        # ran on it, was built from this commit, and belongs to the same candidate run. An installer of another commit carries its own evidence.
        for v in host_variants(manifest):
            want_h = (host_artifacts or {}).get(v)
            hdir = jobs.get(("candidate", v, ""))
            hmeta: Dict[str, Any] = json.loads((hdir / "variant.json").read_text(encoding="utf-8")) if hdir else {}
            hrows: List[Dict[str, str]] = []
            if not want_h:
                hrows.append({"status": "fail", "check": "host_artifacts", "detail": f"a product-wide gate ran on {v}: name that installer (--host-artifacts)"})
            elif not hdir:
                hrows.append({"status": "missing", "check": "candidate job", "detail": f"no candidate job of this build for {v}: the installer {want_h[:12]} is not shown to be of this commit"})
            else:
                if hmeta.get("installer_sha256") != want_h:
                    hrows.append({"status": "fail", "check": "installer_sha256", "detail": f"the candidate job of {v} ran on {str(hmeta.get('installer_sha256'))[:12]}; --host-artifacts names {want_h[:12]}"})
                if not candidate_commit or hmeta.get("candidate_head_sha") != candidate_commit:
                    hrows.append({"status": "fail", "check": "candidate_head_sha", "detail": f"the host installer of {v} was built from {str(hmeta.get('candidate_head_sha'))[:12]}; these groups' commit is "
                                  f"{str(candidate_commit)[:12]}: a product-wide gate on an installer of another commit is run again for this commit"})
                if run_ids and str(hmeta.get("candidate_run_id", "")) not in run_ids:
                    hrows.append({"status": "fail", "check": "candidate_run_id", "detail": f"the host installer of {v} is of run {hmeta.get('candidate_run_id')}, these groups' installers of {sorted(run_ids)}"})
            add("host installer", v, hrows)
            if not hrows:
                host_bindings[v] = {"sha256": want_h, "candidate_head_sha": str(hmeta["candidate_head_sha"]), "candidate_run_id": str(hmeta.get("candidate_run_id", ""))}

    wanted_manual = [g for g in manifest["manual_gates"] if scope != "ci" and RANK[g["scope"]] <= RANK[scope]]
    # One sidecar PER PLATFORM: every hand-run gate of a variant (its installer, or the Store build, or the team image) started the same
    # binary. The variants' binaries differ by nature (Mach-O, ELF, the Store copy's re-signed one), and each is bound to its own variant's bytes.
    sidecars: Dict[str, Dict[str, List[str]]] = {}
    for gate in wanted_manual:
        directory = manual / gate["dir"] if manual else None
        variant = gate["variant"]
        rows = judge(gate, directory / gate["file"], variant) if directory else [{"status": "missing", "check": "", "detail": "no --manual evidence"}]
        if directory and (directory / gate["file"]).is_file():
            # The owner's signature on the gate report covers what the report names: every file this gate was judged on is named with its sha256 (the result, tested.json, and for a real-model gate
            # the original run, its calls, the reviews and their signature), so that changing one of them after the report is signed shows.
            for extra in ("tested.json",) + (("original-functional-gate.json", "calls.jsonl", "reviews.json", "reviews.json.sig") if gate.get("require_replay") else ()):
                if (directory / extra).is_file():
                    touched["manual/" + str((directory / extra).relative_to(manual))] = hashlib.sha256((directory / extra).read_bytes()).hexdigest()
            try:
                tested = json.loads((directory / "tested.json").read_text(encoding="utf-8"))
                assert tested.get("artifact") and re.fullmatch(r"[0-9a-f]{64}", str(tested.get("sha256", "")))
                bind = gate.get("binds")
                if bind == "journey-installer":
                    if scope in ("presign", "release"):
                        want = (journey_artifacts or {}).get(variant)
                        if not want or tested.get("installer_sha256") != want:
                            rows = rows + [{"status": "fail", "check": "installer_sha256", "detail": f"this ran on installer {str(tested.get('installer_sha256'))[:12]}; the candidate {variant} given with --journey-artifacts is {str(want)[:12]}"}]
                elif bind and (scope == "release" or (scope == "presign" and bind != "signed-installer")):
                    want = ((signed if bind == "signed-installer" else artifacts) or {}).get(variant)
                    if groups and variant not in manifest["variants"] and bind == "unsigned-installer":
                        want = (host_artifacts or {}).get(variant)        # a product-wide gate that ran on another group's installer: the one named in host_artifacts
                    if tested.get("installer_sha256") != want or not want:
                        rows = rows + [{"status": "fail", "check": "installer_sha256", "detail": f"this ran on installer {str(tested.get('installer_sha256'))[:12]}; the {'signed' if bind == 'signed-installer' else 'frozen unsigned'} candidate is {str(want)[:12]}"}]
                if scope == "release" and gate.get("bound_hashes"):
                    # the document names the installers it is about: they are the frozen unsigned ones and the signed ones this run is given (found when the negative controls were run on real
                    # artifacts: a signing link with another hash was accepted by this gate; only the publication step's link check noticed)
                    doc_ = json.loads((directory / gate["file"]).read_text(encoding="utf-8"))
                    for which, mapping in gate["bound_hashes"].items():
                        given = (signed if which == "signed" else artifacts) or {}
                        for variant_, dotted in mapping.items():
                            if not given.get(variant_) or dig(doc_, dotted) != given[variant_]:
                                rows = rows + [{"status": "fail", "check": dotted, "detail": f"{gate['file']} names {str(dig(doc_, dotted))[:12]} there; the {which} {variant_} installer is {str(given.get(variant_))[:12]}"}]
                if scope == "release" and gate.get("requires_post_sign_record") and not (post_sign_record_sha256 and post_sign_record):
                    rows = rows + [{"status": "fail", "check": "post_sign_record_sha256", "detail": "this gate is bound to the post-sign record: the release scope refuses it without --post-sign-record"}]
                if scope == "release" and gate.get("record_sha256_key"):
                    # the evidence file is the one the owner-signed post-sign record names (its sha256), not another file with the same shape
                    want_sha = (post_sign_record or {}).get(gate["record_sha256_key"])
                    if not post_sign_record:
                        rows = rows + [{"status": "fail", "check": gate["record_sha256_key"], "detail": "the release scope needs --post-sign-record: this evidence is bound to the post-sign record by its sha256"}]
                    elif not want_sha or hashlib.sha256((directory / gate["file"]).read_bytes()).hexdigest() != want_sha:
                        rows = rows + [{"status": "fail", "check": gate["record_sha256_key"], "detail": f"{gate['file']} is not the file the post-sign record names ({str(want_sha)[:12]})"}]
                if gate.get("kind") == "retention-report" and scope == "release" and gate.get("bound_variants"):
                    # the acceptance of the signed installers is the one that ran on THESE signed bytes: the report names the installers each variant's job ran on (the acceptance's
                    # own installer_sha256 per variant), and they are the signed installers, not the unsigned ones the prebuild was tested on
                    report = json.loads((directory / gate["file"]).read_text(encoding="utf-8"))
                    ran_on = ((report.get("evidence_record") or {}).get("candidate_artifacts") or {}) if isinstance(report, dict) else {}
                    wanted = {v: (signed or {}).get(v) for v in gate["bound_variants"]}
                    if not all(wanted.values()) or {v: ran_on.get(v) for v in gate["bound_variants"]} != wanted or set(ran_on) != set(gate["bound_variants"]):
                        rows = rows + [{"status": "fail", "check": "candidate_artifacts", "detail": f"the report ran on {sorted((v, str(h)[:12]) for v, h in ran_on.items())}; the signed installers are {sorted((v, str(h)[:12]) for v, h in wanted.items())}"}]
                if tested.get("sidecar_sha256"):               # the binary a hand-run harness started, as the harness itself hashed it
                    sidecars.setdefault(variant, {}).setdefault(str(tested["sidecar_sha256"]), []).append(gate["id"])
                bound = gate.get("bind_sha256")
                if bound:                                       # the result itself must name the same bytes as tested.json
                    result = json.loads((directory / gate["file"]).read_text(encoding="utf-8"))
                    if not isinstance(result, dict) or result.get(bound) != tested["sha256"]:
                        rows = rows + [{"status": "fail", "check": bound, "detail": f"the result names {(result or {}).get(bound) if isinstance(result, dict) else None!r}; tested.json names {tested['sha256']}"}]
            except (OSError, ValueError, AssertionError, AttributeError):
                rows = rows + [{"status": "fail", "check": "tested.json", "detail": "the bytes this ran on are not named (artifact, sha256)"}]
        if directory and gate.get("file") == "journey.json" and (directory / "journey.json").is_file():
            rows = rows + journey_harness_rows(directory / "journey.json", harness_repo or REPO_ROOT)
        add(gate["id"], variant, rows)
    for variant_, seen in sorted(sidecars.items()):
        if len(seen) > 1:
            add("one sidecar", variant_, [{"status": "fail", "check": "", "detail": f"the hand-run gates of {variant_} started different sidecar binaries: { {k[:12]: v for k, v in seen.items()} }"}])
    if manual and scope != "ci" and manual.is_dir():
        # a group run is given the same evidence tree as everyone: another group's gates are declared (by the whole list) and not judged here
        known_dirs = {g["dir"] for g in (full_manifest if groups else manifest)["manual_gates"]} | set(manifest.get("manual_inputs", []))
        extra = sorted(e.name for e in manual.iterdir() if e.name not in known_dirs)
        add("declared manual evidence", "-", [{"status": "fail", "check": e, "detail": "evidence that no gate declares an expectation for"} for e in extra])

    if scope != "ci":
        add("safety findings", "-", open_safety_findings(Path(manifest.get("safety_findings_file", str(HERE / "safety_findings.json")))))
    used = set()
    refused: Dict[int, str] = {}
    excepted, blocking = [], []
    for f in findings:
        match = None
        for i, e in enumerate(exceptions):
            if e["gate"] == f["gate"] and e["variant"] == f["variant"] and e["status"] == f["status"] and e.get("check", "") == f["check"]:
                why = exception_refusal(e, scope, candidate_commit, artifacts, signed)
                if why:
                    refused[i] = why
                    continue
                match = i
                break
        if match is None:
            blocking.append(f)
        else:
            used.add(match)
            e = exceptions[match]
            excepted.append({**f, "reason": e["reason"], "approved_by": e["approved_by"], "approver": e.get("_approver", ""), "candidate_commit": e.get("candidate_commit", ""),
                             "installer_sha256": e.get("installer_sha256", "")})
    unused = [{**{k: v for k, v in e.items() if not str(k).startswith("_")}, **({"refused": refused[i]} if i in refused else {})} for i, e in enumerate(exceptions) if i not in used]
    verdict = "NOT QUALIFIED" if blocking else "QUALIFIED WITH LISTED EXCEPTIONS" if excepted else "QUALIFIED"
    classes = {g["id"]: g.get("class", "unclassified") for g in manifest["candidate_gates"] + manifest["upgrade_gates"] + manifest["manual_gates"]}
    by_class: Dict[str, Dict[str, int]] = {}
    for item, key in [(s_["gate"], "satisfied") for s_ in satisfied] + [(b["gate"], "blocking") for b in blocking] + [(e["gate"], "excepted") for e in excepted]:
        cls = "installed-test" if item.startswith("step ") else classes.get(next((i for i in classes if item == i or item.startswith(i + " ")), ""), "retention-meta")
        by_class.setdefault(cls, {"satisfied": 0, "blocking": 0, "excepted": 0})[key] += 1
    record = {"schema": "redevops.evidence-record/1", "scope": scope, "candidate_artifacts": artifacts, "signed_artifacts": signed,
              # a group run is judged against the repository's whole list (the groups are a view of it), so it names that list's digest
              "manifest_sha256": hashlib.sha256(json.dumps(full_manifest if groups else manifest, sort_keys=True).encode("utf-8")).hexdigest(),
              "evidence_classes_never_substitute": "a fixture is not a real service, a source test is not an installed test, a person's step stays pending until a person records it; the counts below are per class",
              "by_class": by_class, "negative_controls_expected": manifest.get("negative_controls", []), "negative_controls_deferred": manifest.get("negative_controls_deferred", []),
              "negative_controls_detected": "not known to this check: they are tests of the merge gate (tests/); a release record cites the merge-gate run that executed them",
              "limitations": manifest["never_covered"] + ["independence: the team's own sessions are all Claude; only the independent-black-box class could be independent, and its independence is the party's own statement"]}
    for item in satisfied:
        item["class"] = "installed-test" if item["gate"].startswith("step ") else classes.get(next((i for i in classes if item["gate"] == i or item["gate"].startswith(i + " ")), ""), "retention-meta")
    return {"scope": scope, "verdict": verdict, "groups": sorted(groups) if groups else None, "host_artifacts": dict(sorted((host_artifacts or {}).items())) if groups else None,
            "host_bindings": dict(sorted(host_bindings.items())) if groups else None,
            "blackbox_artifacts": dict(sorted((package_artifacts or {}).items())) if groups else None,
            "candidate_commit": candidate_commit, "post_sign_record_sha256": post_sign_record_sha256, "post_sign_authenticated": bool(post_sign_authentic) if post_sign_record_sha256 else None,
            "tool_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "nsis_tools_sha256": nsis_tools_sha256(), "satisfied_gates": satisfied, "ui": ui_seen, "evidence_files": touched, "evidence_record": record, "candidate_run_ids": sorted(run_ids), "satisfied": len(satisfied), "blocking": blocking, "excepted": excepted,
            "unused_exceptions": unused, "standing_unsupported": standing,
            "not_in_this_scope": [g["id"] for g in manifest["manual_gates"] if g not in wanted_manual], "never_covered": manifest["never_covered"],
            "not_in_these_groups": sorted({g["id"] for g in full_manifest["manual_gates"]} - {g["id"] for g in manifest["manual_gates"]}) if groups else None}


def render(report: Dict[str, Any]) -> str:
    lines = [f"GATE RETENTION ({report['scope']}): {report['verdict']}   satisfied={report['satisfied']} blocking={len(report['blocking'])} excepted={len(report['excepted'])}"]
    grouped: Dict[Tuple[str, str, str], List[str]] = {}
    for f in report["blocking"]:
        grouped.setdefault((f["status"], f["gate"], f["check"] or f["detail"]), []).append(f["variant"])
    for (status, gate, what), variants in sorted(grouped.items()):
        lines.append(f"  {status.upper():12} {gate}: {what[:150]}  [{', '.join(variants)}]")
    for f in report["excepted"]:
        lines.append(f"  EXCEPTED     {f['gate']} ({f['variant']}) {f['status']}: {f['reason']} (approved by {f.get('approver') or f['approved_by'] + ' - not verified'})")
    for e in report["unused_exceptions"]:
        lines.append(f"  UNUSED EXCEPTION  {e['gate']} ({e['variant']}) {e['status']}: " + (f"REFUSED, {e['refused']}" if e.get("refused") else "it matched nothing; remove it"))
    seen = set()
    for s in report["standing_unsupported"]:
        if (s["gate"], s["check"]) not in seen:
            seen.add((s["gate"], s["check"]))
            lines.append(f"  standing unsupported  {s['gate']}: {s['check']}: {s['reason']}")
    if report["not_in_this_scope"]:
        lines.append("  NOT JUDGED in this scope (still required before the next one): " + ", ".join(report["not_in_this_scope"]))
    for n in report["never_covered"]:
        lines.append("  covered by no gate: " + n)
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scope", choices=SCOPES)
    ap.add_argument("--evidence")
    ap.add_argument("--manual")
    ap.add_argument("--exceptions")
    ap.add_argument("--manifest", default=str(HERE / "required_gates.json"))
    ap.add_argument("--artifacts", help="JSON {variant: sha256} of the frozen unsigned candidate installers (required for presign and release)")
    ap.add_argument("--record-out", help="presign scope only: write the pre-sign qualification record (needs --repo, --candidate-commit, --candidate-tree; only a QUALIFIED report makes one)")
    ap.add_argument("--repo", help="a git checkout that has the candidate commit")
    ap.add_argument("--candidate-commit")
    ap.add_argument("--candidate-tree")
    ap.add_argument("--windows-manifest", help="the Windows x64 prebuild manifest (windows_prebuild_manifest.py): its payloads and run go into the record")
    ap.add_argument("--windows-inner", help="JSON {file name: sha256} of the unsigned inner files of the qualified Windows installers")
    ap.add_argument("--windows-arm64-inner", help="JSON {file name: sha256} of the unsigned inner files of the qualified Windows arm64 installers (none: the arm64 build is not qualified by the record)")
    ap.add_argument("--post-sign-record", help="the owner-signed post-sign record: the NSIS manual verification must name its sha256, and the signing link and the post-sign results must be the files it names; its owner signature is verified by this run")
    ap.add_argument("--post-sign-record-sig", help="its signature (default: the record's file name + .sig)")
    ap.add_argument("--release-pubkey", default=str(REPO_ROOT / "packaging" / "signing" / "release-signing-key.pub"), help="the release key's public key (the owner's signatures on the post-sign record and the exceptions are verified with it)")
    ap.add_argument("--exceptions-sig", help="the owner's signature on the exceptions file (default: the file name + .sig); above the ci scope an exception without it applies to nothing")
    ap.add_argument("--only-variants", help="comma-separated variants: judge only these (the acceptance of the signed Windows installers); no manual gate is required then")
    ap.add_argument("--print-blackbox-package", action="store_true", help="print the input package for the independent party (from --artifacts) and exit")
    ap.add_argument("--signed-artifacts", help="JSON {variant: sha256} of the signed installers (required for release)")
    ap.add_argument("--journey-artifacts", help="JSON {variant: sha256} of the candidate installers a hand-run gate binds that are not candidate "
                                                "variants (the integrated journey's snap; required for presign and release)")
    ap.add_argument("--groups", help="comma-separated platform groups (required_gates.json platform_groups): qualify only their installers, with every gate of their variants and the "
                                     "product-wide ones (a qualifying partial run; --record-out then writes a group record)")
    ap.add_argument("--host-artifacts", help="with --groups: JSON {variant: sha256} of the installers outside the groups that a product-wide gate ran on")
    ap.add_argument("--blackbox-artifacts", help="with --groups: JSON {variant: sha256} of the whole package the independent black-box party was given, when it held more than these groups' installers")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    if (a.host_artifacts or a.blackbox_artifacts) and not a.groups:
        ap.error("--host-artifacts and --blackbox-artifacts go with --groups")
    if a.print_blackbox_package:
        if not a.artifacts:
            ap.error("--print-blackbox-package needs --artifacts")
        print(blackbox_package_body(json.loads(Path(a.manifest).read_text(encoding="utf-8")), json.loads(Path(a.artifacts).read_text(encoding="utf-8"))))
        return 0
    if not (a.scope and a.evidence):
        ap.error("--scope and --evidence are required")
    try:
        manifest = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
        load = lambda f: json.loads(Path(f).read_text(encoding="utf-8")) if f else None      # noqa: E731
        exceptions = load_exceptions(a.exceptions)
        if exceptions and a.scope != "ci":
            why = owner_signature_problem(Path(a.exceptions), Path(a.exceptions_sig or a.exceptions + ".sig"), Path(a.release_pubkey), RELEASE_KEY_FINGERPRINT, EXCEPTIONS_NAMESPACE)
            if why:
                print(f"the exceptions file is not signed by the owner: {why}", file=sys.stderr)
            else:
                for e in exceptions:
                    e["_approver"] = f"release key {RELEASE_KEY_FINGERPRINT}"
        authentic = None
        if a.post_sign_record:
            why = owner_signature_problem(Path(a.post_sign_record), Path(a.post_sign_record_sig or a.post_sign_record + ".sig"), Path(a.release_pubkey), RELEASE_KEY_FINGERPRINT,
                                          signing_module("presign_record").NAMESPACE)
            authentic = not why
            if why:
                print(f"the post-sign record is not authentic: {why}", file=sys.stderr)
        report = evaluate(manifest, a.scope, Path(a.evidence), Path(a.manual) if a.manual else None, exceptions, load(a.artifacts), load(a.signed_artifacts), a.candidate_commit,
                          [v.strip() for v in a.only_variants.split(",")] if a.only_variants else None,
                          hashlib.sha256(Path(a.post_sign_record).read_bytes()).hexdigest() if a.post_sign_record else None,
                          json.loads(Path(a.post_sign_record).read_text(encoding="utf-8")) if a.post_sign_record else None, authentic,
                          load(a.journey_artifacts), [g.strip() for g in a.groups.split(",") if g.strip()] if a.groups else None,
                          load(a.host_artifacts), load(a.blackbox_artifacts))
    except (Misconfigured, OSError, ValueError, KeyError) as e:
        print(f"gate retention is misconfigured: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    text = render(report)
    print(text)
    if a.record_out:
        try:
            if a.scope != "presign" or not (a.repo and a.candidate_commit and a.candidate_tree and a.artifacts):
                raise Misconfigured("--record-out needs --scope presign, --repo, --candidate-commit, --candidate-tree and --artifacts")
            record = build_record(report, manifest, load(a.artifacts), a.repo, a.candidate_commit, a.candidate_tree, load(a.windows_inner), load(a.windows_arm64_inner), load(a.windows_manifest),
                                  hashlib.sha256(Path(a.windows_manifest).read_bytes()).hexdigest() if a.windows_manifest else "")
        except (Misconfigured, OSError, ValueError, KeyError) as e:
            print(f"no pre-sign record was written: {e}", file=sys.stderr)
            return 1
        Path(a.record_out).write_text(json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"pre-sign record written: {a.record_out}")
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("```\n" + text + "\n```\n")
    return {"QUALIFIED": 0, "QUALIFIED WITH LISTED EXCEPTIONS": 3}.get(report["verdict"], 1)


if __name__ == "__main__":
    sys.exit(main())
