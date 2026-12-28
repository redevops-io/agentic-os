"""Offline review of supplied static reports and owner-selected exact Python pins."""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from pathlib import Path


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def coverage_complete(report):
    findings = report.get("findings")
    return (report.get("state") == "done" and report.get("coverage") == "complete"
            and not report.get("error") and report.get("gap_reasons") == []
            and isinstance(findings, list) and type(report.get("findings_total")) is int
            and report["findings_total"] == len(findings)
            and all(isinstance(f, dict) and isinstance(f.get("rule_id"), str)
                    and f["rule_id"].strip() for f in findings))


def propose(content, package, current, fixed):
    """Emit a reviewable diff only. The trusted caller supplies the approved replacement version."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", package):
        raise ValueError("invalid package")
    if current == fixed or not all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", v) for v in (current, fixed)):
        raise ValueError("two distinct numeric releases required")
    before = content.decode().splitlines(keepends=True)
    expected = f"{package}=={current}"
    normalize = lambda name: re.sub(r"[-_.]+", "-", name).lower()
    matches = [i for i, line in enumerate(before)
               if (m := re.match(r"\s*([A-Za-z0-9_.-]+)", line)) and normalize(m[1]) == normalize(package)]
    if len(matches) != 1 or before[matches[0]] != expected + "\n":
        raise ValueError("one unambiguous standalone LF-terminated pin required")
    after = before.copy()
    after[matches[0]] = f"{package}=={fixed}\n"
    return {"base_sha256": digest(content), "candidate_sha256": digest("".join(after).encode()),
            "diff": "".join(difflib.unified_diff(before, after, "a/requirements.txt", "b/requirements.txt", n=0)),
            "status": "review_required"}


def assess_patch(content, package, current, fixed, rule, before, after, tests):
    """Recompute the candidate. Inputs must come from independently authenticated CI."""
    candidate = propose(content, package, current, fixed)
    sha = candidate["candidate_sha256"]
    complete = (coverage_complete(before) and coverage_complete(after)
                and before.get("artifact_sha256") == candidate["base_sha256"]
                and after.get("artifact_sha256") == sha
                and all(before.get(key) and before[key] == after.get(key)
                        for key in ("engine_revision", "database_revision", "scope"))
                and tests.get("artifact_sha256") == sha and tests.get("passed") is True
                and type(tests.get("tests_run")) is int and tests["tests_run"] > 0)
    if complete:
        rows = before["findings"] + after["findings"]
        if isinstance(rule, dict) or any("finding_id" in f for f in rows):
            # Comparing rule counts loses replacements under the same rule. Require
            # stable backend identities on BOTH sides for finding-level review.
            if not isinstance(rule, dict) or not all(
                    isinstance(f.get("finding_id"), str) and f["finding_id"].strip() for f in rows):
                return candidate
            target = (rule.get("rule_id"), rule.get("finding_id"))
            old, new = ({(f["rule_id"], f["finding_id"]) for f in r["findings"]} for r in (before, after))
            if (len(old) == len(before["findings"]) and len(new) == len(after["findings"])
                    and all(isinstance(k, str) and k.strip() for k in target)
                    and target in old and target not in new and not new - old):
                candidate["status"] = "reported_finding_cleared_pending_review"
        elif all(set(f) == {"rule_id"} for f in rows):
            # Legacy reports carry only categories. Preserve their advisory status.
            old, new = ({f["rule_id"] for f in r["findings"]} for r in (before, after))
            if rule in old and rule not in new and not new - old:
                candidate["status"] = "reported_rule_cleared_pending_review"
    return candidate


def local_proposal(content, package, current, approved):
    """Ask the local model to rank approved fixes. Send numeric versions only."""
    from agentic_os.app.llm import governed_text
    from agentic_os.app.llm_settings import load_llm_settings
    from agentic_os.governance.classification import DataClassification
    from . import fixture_mode

    if not isinstance(approved, list) or not 1 <= len(approved) <= 8:
        raise ValueError("expected one to eight approved releases")
    options = {}
    for version in approved:
        if not isinstance(version, str) or len(version) > 40:
            raise ValueError("invalid release")
        options[version] = propose(content, package, current, version)
    if len(current) > 40:
        raise ValueError("invalid current release")
    prompt = ("Choose the smallest forward compatible version change among the supplied fixes. "
              "Prefer the same major and minor. Return only a version string from the list, "
              "or ABSTAIN when no forward version exists. Current " + current + ". Fixes " + json.dumps(approved))
    if fixture_mode.enabled() or fixture_mode.read_refusal("patch ranking"):
        raise ValueError("model ranking disabled in fixture mode")
    settings = load_llm_settings()
    if (settings.base_url or "").rstrip("/") != "http://127.0.0.1:11234/v1":
        raise ValueError("local model route required")
    response = governed_text(prompt, classifications=(DataClassification.SECRET,),
                             max_tokens=512, temperature=0)
    choice = (response or "").strip()
    if choice not in options or tuple(map(int, choice.split("."))) <= tuple(map(int, current.split("."))):
        raise ValueError("no approved forward release selected")
    return {**options[choice], "selected": choice}


if __name__ == "__main__":
    import sys

    # The local review bundle supplies versions and evidence, never commands or file paths.
    command = local_proposal if sys.argv[1:] and sys.argv[1] == "--local-proposal" else assess_patch
    print(json.dumps(command(Path(sys.argv[-1]).read_bytes(), **json.load(sys.stdin)), indent=2))
