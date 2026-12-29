"""Bounded edits for supplied findings. No file writes, shell, service calls or approvals.

The selector may name an existing repair and its matching regression check. The evidence
reader belongs to the trusted caller (for example the local regression runner). Never
accept a selector, receipt, source path or verifier from a model as authority.
"""
from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass
from time import monotonic

from .patch_review import digest


@dataclass(frozen=True)
class Repair:
    kind: str
    path: str
    rule: str
    subject: str
    check: str
    impact: str


REPAIRS = {
    "remove-retired-metadata": Repair(
        "configuration", "deploy/reference-system/redevops-runtime/Chart.yaml",
        "retired-app-version", "appVersion", "chart-metadata",
        "Remove the affected appVersion announcement. No change to deployed image or chart version."),
    "restrict-publish": Repair(
        "infrastructure", "docker-compose.yml", "implicit-bind", "control-plane:8080:8080",
        "compose-loopback", "Publish on loopback by default. Existing remote users need explicit AOS_BIND_ADDR."),
    "isolate-settings": Repair(
        "application", "apps/edge-sentinel/static_scan.py", "credential-export", "STATIC_SCAN_TOKEN",
        "app-environment", "Use the shared app settings loader. Child processes no longer inherit the file credential."),
}


def _select(profile):
    from agentic_os.app.llm import governed_text
    from agentic_os.app.llm_settings import load_llm_settings
    from agentic_os.governance.classification import DataClassification
    from . import fixture_mode

    if fixture_mode.enabled() or fixture_mode.read_refusal("repair selection"):
        return "disabled"
    try:
        settings = load_llm_settings()
        if (settings.base_url or "").rstrip("/") != "http://127.0.0.1:11234/v1":
            return "unavailable"
        # Only these constant descriptions reach the model. No file contents or private identifiers.
        choices = [f"{i}. {name}, test {spec.check}: {spec.impact}"
                   for i, (name, spec) in enumerate(REPAIRS.items(), 1)]
        prompt = (f"Known {profile.kind} finding: {profile.rule} in {profile.path}. "
                  "Select the repair and test pair that matches. Reply only 1, 2, 3 or ABSTAIN.\n"
                  + "\n".join(choices))
        reply = governed_text(prompt, classifications=(DataClassification.SECRET,), max_tokens=1536, temperature=0)
    except (OSError, RuntimeError, ValueError):
        return "unavailable"
    if not reply:
        return "no_result"
    if reply.strip() == "ABSTAIN":
        return "abstained"
    if reply.strip() == str(list(REPAIRS.values()).index(profile) + 1):
        return "selected"
    return "rejected"


def _replace(text, old, new):
    if text.count(old) != 1:
        raise ValueError("ambiguous or absent repair precondition")
    return text.replace(old, new)


def _edit(repair, text):
    if repair == "remove-retired-metadata":
        return _replace(text, '\nappVersion: "0.3.1"\n', "\n")
    if repair == "restrict-publish":
        old = '    ports: ["8080:8080"]\n'
        section = text.split("\n  control-plane:\n")
        if len(section) != 2 or old not in re.split(r"\n  [^ #\n]", section[1], maxsplit=1)[0]:
            raise ValueError("wrong Compose service")
        return _replace(text, old, '    ports: ["${AOS_BIND_ADDR:-127.0.0.1}:8080:8080"]\n')
    if repair == "isolate-settings":
        # A multi-line replacement is restricted to the reviewed historical block.
        if digest(text.encode()) != "36a359cdb942012d839581d70e131bb8ba8e441fbb317f2906af4962d8cefed4":
            raise ValueError("unreviewed scanner adapter revision")
        start, end = text.index("import os\n"), text.index("def configured()")
        return text[:start] + '''from pathlib import Path

import httpx

from agentic_os.app_kit.app_env import app_settings

SETTINGS = app_settings(Path(__file__).resolve().parent)
STATIC_SCAN_MCP_URL = SETTINGS.get("STATIC_SCAN_MCP_URL", "")
STATIC_SCAN_TOKEN = SETTINGS.get("STATIC_SCAN_TOKEN", "")


''' + text[end:]
    raise ValueError("unsupported repair")


def propose(repair, source, *, revision, source_digest, evidence_ref, use_model=False):
    """Return the candidate bytes and a private proposal for a trusted source snapshot."""
    spec = REPAIRS[repair]
    if (not re.fullmatch("[0-9a-f]{40}", revision) or not evidence_ref
            or len(source) > 1024 * 1024 or digest(source) != source_digest):
        raise ValueError("missing evidence or source revision changed")
    start = monotonic()
    old = source.decode()
    new = _edit(repair, old)
    model = _select(spec) if use_model else "not_requested"
    candidate = new.encode()
    diff = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                        "a/" + spec.path, "b/" + spec.path, n=0))
    return candidate, {
        "status": "proposed", "kind": spec.kind, "repair": repair, "path": spec.path,
        "finding": [spec.rule, spec.path, spec.subject], "evidence_ref": evidence_ref,
        "revision": revision, "base_sha256": source_digest, "candidate_sha256": digest(candidate),
        "model": model, "selector": "model" if model == "selected" else "deterministic",
        "elapsed_seconds": round(monotonic() - start, 6), "check": spec.check,
        "impact": spec.impact, "alternative": "retain source pending another candidate",
        "rollback": {"revision": revision, "path": spec.path, "sha256": source_digest},
        "diff": diff, "diff_sha256": digest(diff.encode()),
    }


def build_id(revision, path, artifact):
    """Single-file build identity anchored in the exact base commit."""
    return digest(json.dumps([revision, path, digest(artifact)], separators=(",", ":")).encode())


def compare(proposal, source, candidate, *, revision, read_evidence):
    """Read independently, fail closed. This comparison cannot attest caller-provided reports.

    The trusted runner authenticates by executing each fixed check itself. A remote caller
    must resolve receipts using the existing authenticated QA/CI adapter. Never expose
    this interface as a JSON report-ingest route.
    """
    spec = REPAIRS[proposal["repair"]]
    if revision != proposal["revision"] or digest(source) != proposal["base_sha256"]:
        return "source_or_candidate_changed"
    expected, plan = propose(proposal["repair"], source, revision=revision, source_digest=digest(source),
                             evidence_ref=proposal["evidence_ref"])
    if candidate != expected or any(plan[k] != proposal.get(k) for k in (
            "path", "finding", "check", "candidate_sha256", "diff", "diff_sha256")):
        return "source_or_candidate_changed"
    reports = []
    for data in (source, candidate):
        identity = build_id(revision, spec.path, data)
        report = read_evidence(identity)
        if not report or report.get("build") != identity or report.get("revision") != revision:
            return "wrong_revision"
        if (report.get("artifact_sha256") != digest(data) or report.get("scope") != spec.path
                or report.get("check") != spec.check or not report.get("receipt")):
            return "wrong_scope"
        if (report.get("coverage") != "complete" or report.get("gaps") != []
                or not report.get("source_tree") or not report.get("engine") or not report.get("database")):
            return "incomplete"
        if (not isinstance(report.get("tests"), list) or not report["tests"]
                or not all(isinstance(t, str) and t for t in report["tests"])
                or not isinstance(report.get("failures"), list) or report.get("errors") != []):
            return "tests_unavailable"
        if not isinstance(report.get("findings"), list) or any(
                not isinstance(row, list) or len(row) != 3 or not all(isinstance(v, str) and v for v in row)
                for row in report["findings"]):
            return "incomplete"
        reports.append(report)
    before, after = reports
    if before["receipt"] != proposal["evidence_ref"]:
        return "wrong_base_evidence"
    if any(before[k] != after[k] for k in ("engine", "database", "tests", "source_tree")):
        return "incomparable"
    old, new = ({tuple(f) for f in report["findings"]} for report in reports)
    finding = (spec.rule, spec.path, spec.subject)
    if finding not in old or not before.get("failures"):
        return "not_reproduced"
    if finding in new:
        return "still_present"
    if new - old or after.get("failures") != []:
        return "regression"
    return "cleared_in_test_scope"
