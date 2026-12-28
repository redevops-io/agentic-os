"""Publishing credentials are reachable only from protected environments, never from an untrusted trigger (credential isolation R6).

Static checks over .github/workflows: nothing is run and nothing is contacted. The environments' deployment policies are repository
settings that no file can pin; `release` admits main, release/* and v* tags, `maintenance-release` admits main with a required reviewer,
and `windows-signing` admits the signing branch.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from tests.test_workflow_no_publish import PUBLISH_ALLOWED_WORKFLOWS, workflows

ROOT = Path(__file__).resolve().parent.parent

PROTECTED_ENVIRONMENTS = {"release", "maintenance-release", "windows-signing"}
WRITE_SCOPES = {"contents", "packages", "id-token", "attestations", "deployments", "pages", "releases", "statuses"}
UNTRUSTED_TRIGGERS = {"pull_request", "pull_request_target", "pull_request_review", "pull_request_review_comment", "workflow_run",
                      "issue_comment", "issues", "discussion", "discussion_comment", "fork", "watch"}
# The only secrets a workflow with an untrusted trigger may name: a dashboard reporting token (no repository right) and the privacy
# gate's private denylist (read-only data, and only on a manual dispatch in the pull-request workflow, see test_privacy_scan.py).
UNTRUSTED_TRIGGER_SECRETS = {"QA_DASHBOARD_TOKEN", "PRIVACY_DENYLIST"}
# Store, signing and publishing credentials: named only inside a job that runs in a protected environment.
RELEASE_SECRETS = {"SNAPCRAFT_STORE_CREDENTIALS"}
SECRET = re.compile(r"secrets\.([A-Za-z0-9_]+)")


def _code(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def _triggers(doc: dict) -> set[str]:
    on = doc.get(True, doc.get("on")) or {}
    return {on} if isinstance(on, str) else set(on)


def _environment(job: dict) -> str | None:
    env = job.get("environment")
    return env.get("name") if isinstance(env, dict) else env


def _writes(perms) -> set[str]:
    if perms == "write-all":
        return {"write-all"}
    return {k for k, v in (perms or {}).items() if v == "write"} if isinstance(perms, dict) else set()


def problems(text: str) -> list[str]:
    """Every way a workflow lets a publishing credential be reached outside a protected environment."""
    doc = yaml.safe_load(text) or {}
    jobs = doc.get("jobs") or {}
    out: list[str] = []
    triggers = _triggers(doc)
    if "pull_request_target" in triggers:
        out.append("pull_request_target trigger")
    if triggers & UNTRUSTED_TRIGGERS:
        named = set(SECRET.findall(_code(text))) - {"GITHUB_TOKEN"}
        if named - UNTRUSTED_TRIGGER_SECRETS:
            out.append(f"untrusted trigger names {sorted(named - UNTRUSTED_TRIGGER_SECRETS)}")
    protected = {n for n, j in jobs.items() if isinstance(j, dict) and _environment(j) in PROTECTED_ENVIRONMENTS}
    for name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        in_env = name in protected
        needs = job.get("needs") or []
        behind_env = bool(({needs} if isinstance(needs, str) else set(needs)) & protected)
        writes = _writes(job.get("permissions", doc.get("permissions"))) & (WRITE_SCOPES | {"write-all"})
        if writes and not (in_env or behind_env):
            out.append(f"job {name}: {sorted(writes)} outside a protected environment")
        release_named = set(SECRET.findall(_code(yaml.safe_dump(job)))) & RELEASE_SECRETS
        if release_named and not in_env:
            out.append(f"job {name}: {sorted(release_named)} outside a protected environment")
    return out


def test_every_publishing_job_runs_in_a_protected_environment():
    seen = set()
    for p in workflows():
        if p.name not in PUBLISH_ALLOWED_WORKFLOWS and p.name not in {"windows-signing-r0prime.yml", "windows-signing-r0prime-arm64.yml"}:
            continue
        seen.add(p.name)
        assert problems(p.read_text(encoding="utf-8")) == [], p.name
    assert set(PUBLISH_ALLOWED_WORKFLOWS) <= seen


def test_no_workflow_hands_a_publishing_credential_to_an_untrusted_trigger():
    for p in workflows():
        if "/.github/workflows/" not in p.as_posix():
            continue
        found = [v for v in problems(p.read_text(encoding="utf-8")) if "trigger" in v]
        assert found == [], p.name


NEGATIVE = {
    "publish job without an environment": """
on: {workflow_dispatch: {}}
jobs:
  publish:
    runs-on: ubuntu-latest
    permissions: {contents: read, packages: write}
    steps: [{run: echo}]
""",
    "store credential outside the environment": """
on: {workflow_dispatch: {}}
permissions: {contents: read}
jobs:
  upload:
    runs-on: ubuntu-latest
    steps: [{run: snapcraft upload, env: {SNAPCRAFT_STORE_CREDENTIALS: "${{ secrets.SNAPCRAFT_STORE_CREDENTIALS }}"}}]
""",
    "pull_request_target": """
on: {pull_request_target: {}}
permissions: {contents: read}
jobs:
  t: {runs-on: ubuntu-latest, steps: [{run: echo}]}
""",
    "deploy secret on a pull request": """
on: {pull_request: {}}
permissions: {contents: read}
jobs:
  t: {runs-on: ubuntu-latest, steps: [{run: echo, env: {K: "${{ secrets.DEPLOY_KEY }}"}}]}
""",
    "workflow_run chain with a publishing secret": """
on: {workflow_run: {workflows: [tests], types: [completed]}}
permissions: {contents: read}
jobs:
  t: {runs-on: ubuntu-latest, environment: release, steps: [{run: echo, env: {K: "${{ secrets.SNAPCRAFT_STORE_CREDENTIALS }}"}}]}
""",
    "workflow-wide write-all": """
on: {workflow_dispatch: {}}
permissions: write-all
jobs:
  t: {runs-on: ubuntu-latest, steps: [{run: echo}]}
""",
}


@pytest.mark.parametrize("case", sorted(NEGATIVE))
def test_the_check_refuses(case):
    assert problems(NEGATIVE[case]) != []


def test_the_check_accepts_a_protected_publisher():
    ok = """
on: {workflow_dispatch: {inputs: {confirm: {required: true}}}}
permissions: {contents: read}
jobs:
  publish:
    runs-on: ubuntu-latest
    environment: release
    permissions: {contents: read, packages: write}
    steps: [{run: snapcraft upload, env: {SNAPCRAFT_STORE_CREDENTIALS: "${{ secrets.SNAPCRAFT_STORE_CREDENTIALS }}"}}]
"""
    assert problems(ok) == []
