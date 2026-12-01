#!/usr/bin/env python3
"""May this candidate be called qualified? Compare the evidence of a candidate with the list of gates it MUST have (required_gates.json).

  gate_retention.py --scope ci            --evidence DIR [--exceptions FILE] [--out FILE]
  gate_retention.py --scope qualification --evidence DIR --manual DIR [--exceptions FILE] [--out FILE]
  gate_retention.py --scope release       --evidence DIR --manual DIR [--exceptions FILE] [--out FILE]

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
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
SCOPES = ("ci", "qualification", "release")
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
        return [("the previous version's files are kept", "pass" if doc.get("lost") == [] else "fail"),
                ("the candidate served and finished starting", "pass" if doc.get("served") is True and doc.get("ready") is True else "fail")]
    if kind == "privacy":
        if not isinstance(doc, dict) or not isinstance(doc.get("findings"), list):
            return []
        return [("something was scanned", "pass" if doc.get("files", 0) > 0 else "fail"), ("no finding", "pass" if doc["findings"] == [] else "fail"),
                ("every installer was opened", "pass" if doc.get("installers_not_opened") == [] else "fail")]
    if kind == "person":
        ok = isinstance(doc, dict) and doc.get("result") == "pass" and doc.get("by") and doc.get("date") and doc.get("evidence")
        return [("a person did it and recorded who, when and the evidence", "pass" if ok else "fail")]
    raise Misconfigured("unknown kind " + kind)


def judge_gate(gate: Dict[str, Any], path: Path, variant: str) -> List[Dict[str, str]]:
    """The findings of one gate for one variant: [] when it is satisfied. A finding: {status, check, detail}."""
    if not path.is_file():
        return [{"status": "missing", "check": "", "detail": f"no result file {path.name}"}]
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        return [{"status": "fail", "check": "", "detail": f"{path.name} is not JSON: {e}"}]
    kind = gate.get("kind", "checks")
    rows = special(kind, doc, gate) if kind != "checks" else rows_of(gate, doc)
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
    for key in gate.get("require_keys", []):
        if not (isinstance(doc, dict) and doc.get(key)):
            out.append({"status": "missing", "check": key, "detail": f"{path.name} has no '{key}'"})
    for dotted, want in gate.get("require_equals", {}).items():
        value = dig(doc, dotted)
        if type(value) is not type(want) or value != want:
            out.append({"status": "fail", "check": dotted, "detail": f"{dotted} is {value!r}; {want!r} is required"})
    for dotted, minimum in gate.get("require_numbers", {}).items():
        value = dig(doc, dotted)
        if not (isinstance(value, (int, float)) and value >= minimum):
            out.append({"status": "fail", "check": dotted, "detail": f"{dotted} is {value!r}; at least {minimum} is required"})
    return out


def dig(doc: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        doc = doc.get(part) if isinstance(doc, dict) else None
    return doc


def applies(entry: Dict[str, Any], variant: str, manifest: Dict[str, Any]) -> bool:
    wanted = entry.get("variants", "all")
    if wanted == "all":
        return True
    for w in wanted:
        if w not in manifest["variants"]:
            raise Misconfigured(f"gate {entry.get('id')} names the unknown variant {w!r}")
    return variant in wanted


def load_exceptions(path: Optional[str]) -> List[Dict[str, str]]:
    if not path:
        return []
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    for r in rows:
        missing = [k for k in ("gate", "variant", "status", "reason", "approved_by") if not str(r.get(k, "")).strip()]
        if missing:
            raise Misconfigured(f"an exception lacks {missing}: {r}")
        if r["status"] not in EXCEPTABLE:
            raise Misconfigured(f"an exception for status {r['status']!r}: only {EXCEPTABLE} can be excepted (a failure never)")
        if any("*" in str(r.get(k, "")) for k in ("gate", "variant", "check")):
            raise Misconfigured(f"no wildcards in exceptions: {r}")
    return rows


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


def evaluate(manifest: Dict[str, Any], scope: str, evidence: Optional[Path], manual: Optional[Path], exceptions: List[Dict[str, str]]) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []
    satisfied: List[Dict[str, str]] = []
    standing: List[Dict[str, str]] = []

    def add(gate: str, variant: str, rows: List[Dict[str, str]]) -> None:
        if not rows:
            satisfied.append({"gate": gate, "variant": variant})
        for r in rows:
            findings.append({"gate": gate, "variant": variant, **r})

    jobs, problems = jobs_of(evidence) if evidence else ({}, ["no --evidence"])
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
                fingerprint = json.loads((directory / "ui-identity.json").read_text(encoding="utf-8"))["ui"]["fingerprint"]
                uis.setdefault(str(fingerprint), []).append(variant)
            except (OSError, ValueError, KeyError, TypeError):
                pass                                            # the ui-identity gate itself reports a missing or unreadable record
        for gate in manifest["candidate_gates"]:
            if not applies(gate, variant, manifest):
                continue
            standing += [{"gate": gate["id"], "variant": variant, **a} for a in gate.get("allowed_unsupported", [])]
            add(gate["id"], variant, judge_gate(gate, directory / gate["file"], variant) if directory else [{"status": "missing", "check": "", "detail": "no evidence for this variant"}])
        for step in manifest["candidate_steps"]:
            if not applies(step, variant, manifest):
                continue
            outcome = ((meta.get("steps") or {}).get(step["id"]) or {}).get("outcome")
            add("step " + step["id"], variant, [] if outcome == "success" else
                [{"status": "missing" if outcome is None else "skipped" if outcome == "skipped" else "fail", "check": "", "detail": f"{step['proves']}: step outcome {outcome}"}])
        for source in manifest["upgrade_from"]:
            up = jobs.get(("upgrade", variant, source))
            for gate in manifest["upgrade_gates"]:
                add(f"{gate['id']} from {source}", variant, judge_gate(gate, up / gate["file"], variant) if up else [{"status": "missing", "check": "", "detail": f"no upgrade run from {source}"}])
    if len(uis) > 1:
        add("one UI", "-", [{"status": "fail", "check": "", "detail": f"the variants served different UI bytes: {[(k[:12], v) for k, v in uis.items()]}"}])
    if len(run_ids) > 1:
        add("one candidate", "-", [{"status": "fail", "check": "", "detail": f"the variants tested installers of different builds: {sorted(run_ids)}"}])

    wanted_manual = [g for g in manifest["manual_gates"] if scope != "ci" and (g["scope"] == "qualification" or scope == "release")]
    for gate in wanted_manual:
        directory = manual / gate["dir"] if manual else None
        variant = gate["variant"]
        rows = judge_gate(gate, directory / gate["file"], variant) if directory else [{"status": "missing", "check": "", "detail": "no --manual evidence"}]
        if directory and (directory / gate["file"]).is_file():
            try:
                tested = json.loads((directory / "tested.json").read_text(encoding="utf-8"))
                assert tested.get("artifact") and re.fullmatch(r"[0-9a-f]{64}", str(tested.get("sha256", "")))
            except (OSError, ValueError, AssertionError, AttributeError):
                rows = rows + [{"status": "fail", "check": "tested.json", "detail": "the bytes this ran on are not named (artifact, sha256)"}]
        add(gate["id"], variant, rows)

    used = set()
    excepted, blocking = [], []
    for f in findings:
        match = next((i for i, e in enumerate(exceptions) if e["gate"] == f["gate"] and e["variant"] == f["variant"] and e["status"] == f["status"]
                      and (e.get("check", "") == f["check"])), None)
        if match is None:
            blocking.append(f)
        else:
            used.add(match)
            excepted.append({**f, "reason": exceptions[match]["reason"], "approved_by": exceptions[match]["approved_by"]})
    unused = [e for i, e in enumerate(exceptions) if i not in used]
    verdict = "NOT QUALIFIED" if blocking else "QUALIFIED WITH LISTED EXCEPTIONS" if excepted else "QUALIFIED"
    return {"scope": scope, "verdict": verdict, "candidate_run_ids": sorted(run_ids), "satisfied": len(satisfied), "blocking": blocking, "excepted": excepted,
            "unused_exceptions": unused, "standing_unsupported": standing,
            "not_in_this_scope": [g["id"] for g in manifest["manual_gates"] if g not in wanted_manual], "never_covered": manifest["never_covered"]}


def render(report: Dict[str, Any]) -> str:
    lines = [f"GATE RETENTION ({report['scope']}): {report['verdict']}   satisfied={report['satisfied']} blocking={len(report['blocking'])} excepted={len(report['excepted'])}"]
    grouped: Dict[Tuple[str, str, str], List[str]] = {}
    for f in report["blocking"]:
        grouped.setdefault((f["status"], f["gate"], f["check"] or f["detail"]), []).append(f["variant"])
    for (status, gate, what), variants in sorted(grouped.items()):
        lines.append(f"  {status.upper():12} {gate}: {what[:150]}  [{', '.join(variants)}]")
    for f in report["excepted"]:
        lines.append(f"  EXCEPTED     {f['gate']} ({f['variant']}) {f['status']}: {f['reason']} (approved by {f['approved_by']})")
    for e in report["unused_exceptions"]:
        lines.append(f"  UNUSED EXCEPTION  {e['gate']} ({e['variant']}) {e['status']}: it matched nothing; remove it")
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
    ap.add_argument("--scope", required=True, choices=SCOPES)
    ap.add_argument("--evidence", required=True)
    ap.add_argument("--manual")
    ap.add_argument("--exceptions")
    ap.add_argument("--manifest", default=str(HERE / "required_gates.json"))
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    try:
        manifest = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
        report = evaluate(manifest, a.scope, Path(a.evidence), Path(a.manual) if a.manual else None, load_exceptions(a.exceptions))
    except (Misconfigured, OSError, ValueError, KeyError) as e:
        print(f"gate retention is misconfigured: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    text = render(report)
    print(text)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("```\n" + text + "\n```\n")
    return {"QUALIFIED": 0, "QUALIFIED WITH LISTED EXCEPTIONS": 3}.get(report["verdict"], 1)


if __name__ == "__main__":
    sys.exit(main())
