"""No workflow in this tree can create a release or publish anything, except the few named ones below (R0-prime,
decision pins-05; narrowly reversed 2026-11-19, owner-approved, for exactly the workflows in
PUBLISH_ALLOWED_WORKFLOWS and OIDC_SIGNING_WORKFLOWS - everything else is still refused in full).

The v0.3.2 native-packaging workflow had a `release` job that published UNSIGNED installers to a GitHub Release
on any `v*` tag. These tests fail on that workflow (feeca065) and pass once the job is gone. They are static:
nothing is run, nothing is contacted.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

import yaml
ROOT = Path(__file__).resolve().parent.parent

PUBLISH_ACTIONS = ("softprops/action-gh-release", "actions/create-release", "actions/upload-release-asset",
                   "ncipollo/release-action", "marvinpinto/action-automatic-releases", "pypa/gh-action-pypi-publish",
                   "docker/build-push-action", "JamesIves/github-pages-deploy-action", "peaceiris/actions-gh-pages")
PUBLISH_COMMANDS = re.compile(r"gh\s+release(?!\s+download\b)|gh\s+api\b|twine\s+upload|npm\s+publish|cargo\s+publish|docker\s+push|"
                              r"git\s+push|git\s+tag|vsce\s+publish|uv\s+publish|pip\s+upload|publish\.py\s+(github|r2)\b", re.I)
WRITE_PERMS = re.compile(r"^\s*(contents|packages|id-token|deployments|pages|releases|attestations|statuses)\s*:\s*write\b|"
                         r"^\s*permissions\s*:\s*write-all", re.I | re.M)


def violations(text: str) -> list[str]:
    """Everything in a workflow document that could publish, create a release or write with the token."""
    out: list[str] = []
    doc = yaml.safe_load(text)
    jobs = (doc or {}).get("jobs", {}) or {}
    for name, job in jobs.items():
        if re.search(r"release|publish|deploy", name, re.I):
            out.append(f"job named {name!r}")
        for step in (job.get("steps") or []):
            uses = str(step.get("uses", ""))
            if any(uses.startswith(a) for a in PUBLISH_ACTIONS):
                out.append(f"job {name}: publishing action {uses}")
            if PUBLISH_COMMANDS.search(str(step.get("run", ""))):
                out.append(f"job {name}: publishing command in a run step")
        if "if" in job and "refs/tags" in str(job["if"]):
            out.append(f"job {name}: gated on a tag ref")
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    if WRITE_PERMS.search(code):
        out.append("a write permission (contents/packages/id-token/... : write, or write-all)")
    if "secrets." in code:
        out.append("uses secrets.*")
    return out


def workflows() -> list[Path]:
    r = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True, check=True)
    return [ROOT / f for f in r.stdout.splitlines()
            if re.search(r"(^|/)\.github/workflows/[^/]+\.ya?ml$", f) or re.search(r"(^|/)\.gitea/workflows/", f)
            or re.search(r"(^|/)\.gitlab-ci\.yml$", f)]


# Workflows that main carries and that read a secret WITHOUT being able to publish: a read-only token (permissions: contents: read,
# which `violations` already enforces for every workflow) used to read other repositories' tags. The exception is per file and
# narrow: it only lifts the "uses secrets.*" finding, never the publishing/permission findings (convergence stage 2, decision F7).
READ_ONLY_SECRET_WORKFLOWS = {"pin-currency.yml": "weekly pin-currency report; optional read-only PAT, falls back to github.token"}

# The weekly Market Intelligence run (apps/market-radar/seo_weekly.py). Its own token stays read-only; it may name exactly two
# owner-provided secrets: a token limited to the five site repositories, used only to open DRAFT pull requests with recommendations
# (apps/market-radar/test_seo_prs.py proves there is no merge path and that only its own branch is pushed), and a read-only Search
# Console key. It names no other secret and contains no publishing command of its own.
MARKET_INTELLIGENCE_WORKFLOWS = {"market-intelligence-weekly.yml": ("MI_SITE_PR_TOKEN", "GSC_SA_KEY_JSON")}

# Workflows that main carries and that REPORT or READ, and can publish nothing. Each exception is per file and checked
# below: the token stays read-only (`violations` still reports any write permission), the only secret named is the one
# listed, and every `gh api` call is a plain GET.
REPORT_SECRET = "QA_DASHBOARD_TOKEN"                  # sends test results to the QA dashboard; no repository right
REPORTING_WORKFLOWS = {"tests.yml": "reports the test results", "report-qa-jobs.yml": "reports a finished run's job results"}
READ_ONLY_API_WORKFLOWS = {"report-qa-jobs.yml": "reads a finished run's job list",
                           "published-artifacts-acceptance.yml": "reads a published release's record to check it",
                           "release-state-check.yml": "reads a release page and downloads its installers to check their release state",
                           "desktop-candidate-acceptance.yml": "reads the head commit of the packaging run whose installers it tests, to name it in its result",
                           "integrated-journey.yml": "reads the native-packaging run whose installer it tests, its artifacts and how far main has moved since"}
_API_WRITES = re.compile(r"(^|\s)(-X|--method|-f|-F|--field|--raw-field|--input)([\s=]|$)")


# Read-only checks that need the privacy gate's private denylist (scripts/release/privacy_scan.py): the ONE secret each may name. Their token
# stays read-only (`violations` still reports any write permission) and tests/test_privacy_scan.py checks how the value is handled.
PRIVACY_SECRET = "PRIVACY_DENYLIST"
# Sidekick's model qualification against hosted model APIs: manual, in the protected `model-qualification` environment (the owner
# approves each run), a read-only token, and exactly the two provider keys. It records chosen entry ids, tokens and times only.
MODEL_QUALIFICATION_WORKFLOWS = {"sidekick-model-qualification.yml": ("KIMI_API_KEY", "XAI_API_KEY")}
PRIVACY_CHECK_WORKFLOWS = {"published-artifacts-acceptance.yml": "scans a published release; the list on manual dispatch only",
                           "publication-privacy-watch.yml": "scans what is public, after publication"}


def read_only_exceptions(name: str, text: str, found: list[str]) -> list[str]:
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    if name in PRIVACY_CHECK_WORKFLOWS and "uses secrets.*" in found:
        named = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", code))
        assert named == {PRIVACY_SECRET}, f"{name} may name only {PRIVACY_SECRET}, not {sorted(named)}"
        found = [v for v in found if v != "uses secrets.*"]
    if name in MARKET_INTELLIGENCE_WORKFLOWS and "uses secrets.*" in found:
        named = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", code))
        assert named == set(MARKET_INTELLIGENCE_WORKFLOWS[name]), f"{name} may name only {MARKET_INTELLIGENCE_WORKFLOWS[name]}, not {sorted(named)}"
        assert yaml.safe_load(text)["permissions"] == {"contents": "read"}, name
        found = [v for v in found if v != "uses secrets.*"]
    if name in MODEL_QUALIFICATION_WORKFLOWS and "uses secrets.*" in found:
        named = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", code))
        assert named == set(MODEL_QUALIFICATION_WORKFLOWS[name]), f"{name} may name only {MODEL_QUALIFICATION_WORKFLOWS[name]}, not {sorted(named)}"
        doc = yaml.safe_load(text)
        assert doc["permissions"] == {"contents": "read"}, name
        assert set(doc.get("on", doc.get(True, {}))) == {"workflow_dispatch"}, f"{name} runs by hand only"
        assert all(j.get("environment") == "model-qualification" for j in doc["jobs"].values()), f"{name}: every job in the protected environment"
        found = [v for v in found if v != "uses secrets.*"]
    if name in REPORTING_WORKFLOWS and "uses secrets.*" in found:
        named = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", code))
        assert named == {REPORT_SECRET}, f"{name} may name only {REPORT_SECRET}, not {sorted(named)}"
        found = [v for v in found if v != "uses secrets.*"]
    if name in READ_ONLY_API_WORKFLOWS:
        calls = re.findall(r"gh\s+api\b[^\n]*", code)
        assert calls and not [c for c in calls if _API_WRITES.search(c.split("--jq")[0])], f"{name}: every gh api call must only read"
        without = re.sub(r"gh\s+api\b", "gh read", text)
        found = [v for v in found if not (v.endswith("publishing command in a run step") and not any(
            x.endswith("publishing command in a run step") for x in violations(without)))]
    return found


# id-token: write used ONLY to authenticate to a real signing service via OIDC (azure/login) - never to publish a
# release, push an image or write any secret. The exception lifts just the one "write permission" finding; a
# publish action, a release-shaped job name, or secrets.* usage in the same file would still fail this test.
OIDC_SIGNING_WORKFLOWS = {
    "windows-signing-r0prime.yml": "Azure Trusted Signing OIDC login for the two real-signing jobs; no stored secret, no publish action",
    "windows-signing-r0prime-arm64.yml": "same as windows-signing-r0prime.yml, second architecture (ARM64) of the same release; no stored secret, no publish action",
}

# Owner-approved, narrow reversal of pins-05 (2026-11-19): these named workflows MAY publish - each one is
# workflow_dispatch-only, requires a typed confirmation input (a person acts, not a push/PR/schedule), and
# publishes only already-signed, already-gate-checked artifacts. This is still "no workflow may publish by
# accident": every OTHER file in the tree is still held to the full, zero-exception check below.
PUBLISH_ALLOWED_WORKFLOWS = {
    "backfill-linux-sources.yml": "adds the exact Ubuntu sources (and inventories) of the Linux bundles an EXISTING release already distributes to that release, from main only, in the release environment; add-only, never installers (tests/test_backfill_linux_sources.py pins its guards)",
    "oci-desktop-release.yml": "GHCR publish of the whole signed desktop set (a byte-identical mirror of the published GitHub Release's installers and SBOMs, and the Windows on Arm installers named under ghcr_artifacts, with that signing run's evidence) bound to the owner-signed release manifest, from release/0.6.0 only, in the release environment; every tag verified before any push, add-only, never overwrites a tag (tests/test_windows_arm64_qualification.py pins its guards)",
    "oci-edge-sentinel.yml": "signed GHCR publish of the Edge Sentinel standalone image",
    "oci-maintenance-release.yml": "signed GHCR publish of a patch of already published runtime and Projects images, dispatched from main only and approved in the maintenance-release environment; never installers",
    "oci-redevops-ts.yml": "signed GHCR publish of the single-pull bundle, from main only; container images and a compose artifact, never installers",
    "oci-release.yml": "signed GHCR publish of the runtime and Projects images, built from a release tag contained in main; never installers",
    "oci-suite-release.yml": "signed GHCR publish of the six public community suite images (rails-suite-<suite>, Dockerfile.suite), built from a release tag contained in main; never installers",
    "oci-redevops-projects.yml": "signed GHCR publish of the Projects UI standalone image (redevops-projects), gated on the UI source actually being published",
    "release-publish.yml": "GitHub Release of the R0-prime desktop platform groups (windows, linux-deb, linux-appimage, the snap's sources), from release/0.6.0 only, gated on the distribution gate passing: a prerelease of release candidates (channel github-prerelease) or a DRAFT release of releases that only the owner makes public (channel github-release); never replaces an asset",
    "snap-railsapps.yml": "build and Snap Store candidate-channel publish of railsapps (never edge, beta or stable), gated on the distribution gate, the privacy gate, the exact-source gate and a confirmation phrase naming the known SNAP-D1 defect",
    "snap-railsapps-metadata.yml": "Snap Store listing text (summary/description/icon) push for railsapps via `snapcraft upload-metadata`, no new revision published",
}


def test_the_tree_has_workflows_and_none_can_publish():
    wfs = workflows()
    assert any(p.name == "native-packaging.yml" for p in wfs)
    for p in wfs:
        text = p.read_text(encoding="utf-8")
        found = violations(text)
        if p.name in READ_ONLY_SECRET_WORKFLOWS:
            doc = yaml.safe_load(text)
            assert doc["permissions"] == {"contents": "read"}, p.name       # the exception is only for a read-only token
            found = [v for v in found if v != "uses secrets.*"]
        if p.name in OIDC_SIGNING_WORKFLOWS:
            found = [v for v in found if v != "a write permission (contents/packages/id-token/... : write, or write-all)"]
        found = read_only_exceptions(p.name, text, found)
        if p.name in PUBLISH_ALLOWED_WORKFLOWS:
            doc = yaml.safe_load(text)
            triggers = doc.get(True, doc.get("on", {})) or {}
            assert set(triggers) == {"workflow_dispatch"}, \
                f"{p.name}: a publish-allowed workflow must be workflow_dispatch-only, got {sorted(triggers)}"
            assert "confirm" in (triggers["workflow_dispatch"].get("inputs") or {}), \
                f"{p.name}: a publish-allowed workflow must require a typed confirmation input"
            found = []
        assert found == [], str(p.relative_to(ROOT))


def test_only_the_signed_desktop_publisher_creates_a_github_release():
    """Whatever else may publish an image or a store listing, installers reach a release through one workflow. The one other file that
    writes to a release, the sources backfill, only uploads source files to a release that exists (never creates, edits or deletes)."""
    makers = []
    for p in workflows():
        code = "\n".join(l for l in p.read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("#"))
        if re.search(r"gh\s+release\s+(create|upload)", code) or any(a in code for a in PUBLISH_ACTIONS[:5]):
            makers.append(p.name)
    assert sorted(makers) == ["backfill-linux-sources.yml", "release-publish.yml"]
    backfill = "\n".join(l for l in (ROOT / ".github/workflows/backfill-linux-sources.yml").read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("#"))
    assert not re.search(r"gh\s+release\s+(create|edit|delete)|--clobber|action-gh-release", backfill)


def test_the_bundle_publisher_runs_from_main_only_signs_by_digest_and_overwrites_nothing():
    text = (ROOT / ".github/workflows/oci-redevops-ts.yml").read_text(encoding="utf-8")
    assert '[ "$GITHUB_REF" = "refs/heads/main" ]' in text and '[ "$CONFIRM" = "PUBLISH $TAG" ]' in text
    assert re.search(r'cosign sign --yes --recursive "ghcr\.io/redevops-io/redevops-projects@\$\{\{ steps\.build\.outputs\.digest \}\}"', text)
    assert "Refuse to overwrite an existing" in text and "contents: write" not in text


def test_one_workflow_publishes_the_bundle_and_the_retired_one_is_gone_and_allowed_nowhere():
    """oci-redevops-ts-bundle.yml published the same package from another branch, without verifying its signature or staging first. Retired
    2026-12-03: the file is gone, no list lets it publish, and no other workflow publishes a compose application or names the package to push."""
    retired = "oci-redevops-ts-bundle.yml"
    assert not any(p.name == retired for p in workflows())
    assert retired not in {**PUBLISH_ALLOWED_WORKFLOWS, **OIDC_SIGNING_WORKFLOWS, **READ_ONLY_SECRET_WORKFLOWS}
    code = {p.name: "\n".join(l for l in p.read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("#")) for p in workflows()}
    assert [n for n, c in code.items() if re.search(r"compose\b[^\n]*\bpublish\b[^\n]*--app", c)] == ["oci-redevops-ts.yml"]
    assert not [n for n, c in code.items() if re.search(r"\b(uses|workflow run)\b[^\n]*oci-redevops-ts-bundle", c)]


def test_the_release_image_publisher_builds_only_a_tag_contained_in_main_signs_it_and_overwrites_nothing():
    text = (ROOT / ".github/workflows/oci-release.yml").read_text(encoding="utf-8")
    assert '[ "$GITHUB_REF" = "refs/tags/$REF" ]' in text and '[ "$CONFIRM" = "PUBLISH $REF" ]' in text
    assert 'git merge-base --is-ancestor "$COMMIT" origin/main' in text and "Refuse to overwrite an existing tag" in text
    assert 'cosign sign --yes --recursive "ghcr.io/redevops-io/${NAME}@${{ steps.build.outputs.digest }}"' in text
    assert "contents: write" not in text


def test_the_suite_image_publisher_keeps_the_release_publishers_guards():
    """oci-suite-release.yml is allowlisted on the same terms as oci-release.yml: a release tag contained in main, a typed confirmation,
    no overwrite, the privacy gates before and after the push, signed by digest (tests/test_suite_images.py checks the rest)."""
    text = (ROOT / ".github/workflows/oci-suite-release.yml").read_text(encoding="utf-8")
    assert '[ "$GITHUB_REF" = "refs/tags/$REF" ]' in text and '[ "$CONFIRM" = "PUBLISH $REF" ]' in text
    assert 'git merge-base --is-ancestor "$COMMIT" origin/main' in text and "Refuse to overwrite an existing tag" in text
    assert "image_gate.py scan-layout" in text and "image_gate.py verify-pushed" in text
    assert 'cosign sign --yes --recursive "ghcr.io/redevops-io/${NAME}@${{ steps.build.outputs.digest }}"' in text
    assert "contents: write" not in text and set(re.findall(r"secrets\.([A-Za-z0-9_]+)", text)) == {"GITHUB_TOKEN", "PRIVACY_DENYLIST"}


# -- the maintenance publisher ----------------------------------------------------------------------------------------------------------
# Its entry in PUBLISH_ALLOWED_WORKFLOWS lifts EVERY finding of violations() for the file, so what holds it back is pinned here, guard by
# guard. One guard is a repository setting that no file can pin: the Environment `maintenance-release` requires a reviewer.
MAINTENANCE = "oci-maintenance-release.yml"
MAINTENANCE_INPUT_ENV = {"BASE_TAG": "${{ inputs.base_tag }}", "REF": "${{ inputs.ref }}", "CONFIRM": "${{ inputs.confirm }}"}
MAINTENANCE_IMAGE_PERMS = {"contents": "read", "packages": "write", "id-token": "write", "attestations": "write"}
GUARDED_NAMES = set(MAINTENANCE_INPUT_ENV) | {"GITHUB_REF"}


def maintenance_guard_problems(text: str) -> list[str]:
    """Every way the maintenance publisher has stopped being what its allow-list entry says it is. Empty: all guards are there."""
    doc = yaml.safe_load(text)
    out: list[str] = []
    triggers = doc.get(True, doc.get("on")) or {}
    if set(triggers) != {"workflow_dispatch"}:
        return [f"triggers are {sorted(triggers)}, not workflow_dispatch only"]
    inputs = (triggers["workflow_dispatch"] or {}).get("inputs") or {}
    if not all((inputs.get(k) or {}).get("required") for k in ("base_tag", "ref", "confirm")):
        out.append("base_tag, ref and confirm are not all required inputs")
    if doc.get("permissions") != {"contents": "read"}:
        out.append("the workflow token is not read-only by default")
    if doc.get("env") != MAINTENANCE_INPUT_ENV:
        out.append("the values the guards compare do not come straight from the inputs")
    jobs = doc.get("jobs") or {}
    if list(jobs) != ["guards", "authorize", "images"]:
        return out + [f"the jobs are {list(jobs)}, not guards, authorize, images"]
    guards, authorize, images = jobs["guards"], jobs["authorize"], jobs["images"]

    # the chain: guards, then a person's approval, then publication, with nothing that lets a job run when the one before it did not succeed
    if authorize.get("needs") != "guards":
        out.append("authorize does not need guards")
    if authorize.get("environment") != "maintenance-release":
        out.append("authorize does not run in the environment maintenance-release")
    if images.get("needs") != "authorize":
        out.append("the publishing job does not need authorize")
    for name, job in jobs.items():
        if "if" in job or "continue-on-error" in job or "uses" in job:
            out.append(f"job {name}: if / continue-on-error / reusable workflow")
        if set(job.get("env") or {}) & GUARDED_NAMES:
            out.append(f"job {name}: overrides a guarded value")
        for step in job.get("steps") or []:
            if "if" in step:
                out.append(f"job {name}: a conditional step")
            if set(step.get("env") or {}) & GUARDED_NAMES:
                out.append(f"job {name}: a step overrides a guarded value")
            if step.get("continue-on-error") and not str(step.get("name", "")).startswith("Vulnerability scan report"):
                out.append(f"job {name}: a step that may fail silently")

    # permissions: only the publishing job writes, and never to the repository
    # guards also qualifies the commit (read-only API calls: the one extra permission is `checks: read`); authorize holds nothing
    if guards.get("permissions") not in (None, {"contents": "read"}, {"contents": "read", "checks": "read"}) or authorize.get("permissions") not in (None, {"contents": "read"}):
        out.append("a job before the approval has more than a read token")
    if images.get("permissions") != MAINTENANCE_IMAGE_PERMS:
        out.append("the publishing job's permissions changed")
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    if re.search(r"contents[\"']?\s*:\s*[\"']?write|write-all", code):
        out.append("contents: write (or write-all)")
    if re.search(r"gh\s+release|gh\s+workflow|git\s+push|git\s+tag", code):
        out.append("a command that writes to the repository, a release or another workflow")
    # `gh api` only in guards' qualification step, and only to read (GET: no write method, no request body); nowhere after the approval
    qualify = [s for s in guards.get("steps") or [] if str(s.get("name", "")).startswith("Qualify the exact commit")]
    if len(qualify) != 1:
        out.append("guards has no qualification step of the exact commit")
    allowed = str(qualify[0].get("run", "")) if len(qualify) == 1 else None
    for name, job in jobs.items():
        for s in job.get("steps") or []:
            run = str(s.get("run", ""))
            if re.search(r"gh\s+api\b", run) and run != allowed:
                out.append(f"job {name}: `gh api` outside the read-only qualification step of guards")
    if allowed and re.search(r"(-X|--method)[\s=]+(?!GET\b)\w+|--input\b|--field\b|--raw-field\b", allowed):
        out.append("the qualification step calls the API with something other than GET")
    if set(re.findall(r"secrets\.([A-Za-z0-9_]+)", code)) != {"GITHUB_TOKEN", "PRIVACY_DENYLIST"} or re.search(r"secrets\s*:\s*inherit", code):
        out.append("the secrets it names changed")

    # the refusals: the first thing that happens is the ref check and the typed phrase
    first = str((guards.get("steps") or [{}])[0].get("run", ""))
    if '[ "$GITHUB_REF" = "refs/heads/main" ] || {' not in first:
        out.append("a dispatch from a ref other than main is not refused first")
    if '[ "$CONFIRM" = "PUBLISH $REF FROM $BASE_TAG" ] || {' not in first:
        out.append("the confirmation phrase is not checked first")
    for name in ("guards", "images"):
        if not any("trusted/scripts/release/maintenance_release_checks.py scope" in str(s.get("run", "")) for s in jobs[name].get("steps") or []):
            out.append(f"job {name}: no scope guard from the trusted checkout")

    # the trusted code is the dispatched ref's (main); the tag's tree is data and is never executed
    for name, job in jobs.items():
        for step in job.get("steps") or []:
            uses, with_ = str(step.get("uses", "")), step.get("with") or {}
            if uses.startswith("actions/checkout@") and with_.get("path") != ("src" if "ref" in with_ else "trusted"):
                out.append(f"job {name}: a checkout of another ref outside src/, or of the dispatched ref outside trusted/")
            if any(uses.startswith(a) for a in PUBLISH_ACTIONS if a != "docker/build-push-action"):
                out.append(f"job {name}: publishing action {uses}")
            if re.search(r"(?m)(?:^|[;&|]\s*)\s*(?:\./|(?:bash|sh|source|python3?(?:\s+-I)?)\s+)src/", str(step.get("run", ""))):
                out.append(f"job {name}: executes a file of the tag's tree")

    # exactly one step pushes, after every check; signing comes after the pushed image was compared with the scanned one
    for name in ("guards", "authorize"):
        if any(str(s.get("uses", "")).startswith("docker/") for s in jobs[name].get("steps") or []):
            out.append(f"job {name}: docker actions before the approval")
    steps = images.get("steps") or []
    pushers = [i for i, s in enumerate(steps)
               if "push=true" in str((s.get("with") or {}).get("outputs", "")) or str((s.get("with") or {}).get("push", "")).lower() == "true"
               or re.search(r"docker\s+(?:buildx\s+)?(?:image\s+)?push|--push\b", str(s.get("run", "")))]
    if len(pushers) != 1:
        return out + [f"{len(pushers)} steps push"]
    before = "\n".join(str(s.get("run", "")) for s in steps[:pushers[0]])
    after = "\n".join(str(s.get("run", "")) for s in steps[pushers[0] + 1:])
    for needle in ("already exists; tags are never moved", "cosign verify ", "maintenance_release_checks.py equivalence", "image_gate.py scan-layout"):
        if needle not in before:
            out.append(f"not checked before the push: {needle!r}")
    if not ("image_gate.py verify-pushed" in after and "cosign sign " in after and after.index("image_gate.py verify-pushed") < after.index("cosign sign ")):
        out.append("the pushed image is not verified before it is signed")
    return out


def _maintenance_text() -> str:
    return (ROOT / ".github/workflows" / MAINTENANCE).read_text(encoding="utf-8")


def test_the_maintenance_publisher_keeps_every_guard_its_allow_list_entry_relies_on():
    assert MAINTENANCE in PUBLISH_ALLOWED_WORKFLOWS
    text = _maintenance_text()
    assert maintenance_guard_problems(text) == []
    assert maintenance_guard_problems(yaml.safe_dump(yaml.safe_load(text), sort_keys=False)) == []      # the form the changes below are made in


@pytest.mark.parametrize("ref,confirm,passes", [
    ("refs/heads/main", "PUBLISH v1.2.4 FROM v1.2.3", True),
    ("refs/heads/release/0.6.0", "PUBLISH v1.2.4 FROM v1.2.3", False),
    ("refs/heads/some-branch", "PUBLISH v1.2.4 FROM v1.2.3", False),
    ("refs/tags/v1.2.4", "PUBLISH v1.2.4 FROM v1.2.3", False),
    ("refs/heads/main", "PUBLISH v1.2.4", False),
    ("refs/heads/main", "", False),
])
def test_the_maintenance_publishers_first_step_really_refuses(ref, confirm, passes):
    """The step's own script, run: only a dispatch from main with the exact phrase gets past it."""
    script = yaml.safe_load(_maintenance_text())["jobs"]["guards"]["steps"][0]["run"]
    env = {"PATH": "/usr/bin:/bin", "GITHUB_REF": ref, "CONFIRM": confirm, "REF": "v1.2.4", "BASE_TAG": "v1.2.3"}
    q = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
    assert (q.returncode == 0) is passes, (q.returncode, q.stdout)


def _drop_from_first_step(doc, needle):
    step = doc["jobs"]["guards"]["steps"][0]
    assert needle in step["run"]
    step["run"] = "\n".join(l for l in step["run"].splitlines() if needle not in l)


def _add_image_step(doc, step):
    doc["jobs"]["images"]["steps"].append(step)


@pytest.mark.parametrize("change", [
    lambda d: d[True].update({"push": {"tags": ["v*"]}}),
    lambda d: d[True].update({"schedule": [{"cron": "0 0 * * *"}]}),
    lambda d: d[True]["workflow_dispatch"]["inputs"]["confirm"].update({"required": False}),
    lambda d: _drop_from_first_step(d, "refs/heads/main"),
    lambda d: _drop_from_first_step(d, '"$CONFIRM"'),
    lambda d: d["jobs"]["authorize"].pop("environment"),
    lambda d: d["jobs"]["authorize"].update({"environment": "other"}),
    lambda d: d["jobs"]["authorize"].pop("needs"),
    lambda d: d["jobs"]["images"].update({"needs": "guards"}),
    lambda d: d["jobs"]["images"].pop("needs"),
    lambda d: d["jobs"]["images"].update({"if": "always()"}),
    lambda d: d["jobs"]["guards"]["steps"][-1].update({"continue-on-error": True}),
    lambda d: d["jobs"]["images"]["permissions"].update({"contents": "write"}),
    lambda d: d.update({"permissions": {"contents": "write"}}),
    lambda d: d["jobs"].update({"extra": {"runs-on": "ubuntu-latest", "steps": [{"run": "echo"}]}}),
    lambda d: _add_image_step(d, {"run": "gh release create v1 x"}),
    lambda d: _add_image_step(d, {"uses": "softprops/action-gh-release@v2"}),
    lambda d: _add_image_step(d, {"run": "echo", "env": {"T": "${{ secrets.OTHER }}"}}),
    lambda d: _add_image_step(d, {"run": "bash src/scripts/release/oci_prepare.sh"}),
    lambda d: _add_image_step(d, {"run": "docker push ghcr.io/x/y:z"}),
    lambda d: d["jobs"]["guards"].update({"env": {"CONFIRM": "PUBLISH x FROM y"}}),
    lambda d: _add_image_step(d, {"run": "gh api repos/o/r/commits/x/check-runs"}),
    lambda d: d["jobs"]["guards"]["steps"].remove(next(s for s in d["jobs"]["guards"]["steps"] if s.get("name", "").startswith("Qualify the exact commit"))),
    lambda d: d["jobs"]["guards"]["permissions"].update({"contents": "write"}),
    lambda d: d["jobs"]["guards"]["permissions"].update({"packages": "write"}),
    lambda d: next(s for s in d["jobs"]["guards"]["steps"] if s.get("name", "").startswith("Qualify the exact commit")).update(
        {"run": next(s for s in d["jobs"]["guards"]["steps"] if s.get("name", "").startswith("Qualify the exact commit"))["run"] + "\ngh api -X POST repos/o/r/git/refs"}),
])
def test_the_maintenance_guard_check_notices_each_removed_guard(change):
    doc = yaml.safe_load(_maintenance_text())
    change(doc)
    assert maintenance_guard_problems(yaml.safe_dump(doc, sort_keys=False)), "a weakened maintenance publisher went unnoticed"


# -- the Snap listing publisher ---------------------------------------------------------------------------------------------------------
# It pushes the Store listing text from whatever tree it is dispatched on, with the repository's store credential. snap/snapcraft.yaml is
# what it needs from that tree, so wherever that file is, only the ref check in its first step keeps it to the release branch.
SNAP_LISTING = "snap-railsapps-metadata.yml"
SNAP_LISTING_PHRASE = "UPDATE STORE LISTING TEXT FOR railsapps"


@pytest.mark.parametrize("ref,confirm,passes", [
    ("refs/heads/release/0.6.0", SNAP_LISTING_PHRASE, True),
    ("refs/heads/main", SNAP_LISTING_PHRASE, False),
    ("refs/heads/some-branch", SNAP_LISTING_PHRASE, False),
    ("refs/heads/release/0.6.0-copy", SNAP_LISTING_PHRASE, False),
    ("refs/heads/backup/release-0.6.0", SNAP_LISTING_PHRASE, False),
    ("refs/tags/v0.6.0", SNAP_LISTING_PHRASE, False),
    ("", SNAP_LISTING_PHRASE, False),
    ("refs/heads/release/0.6.0", "UPDATE STORE LISTING TEXT", False),
])
def test_the_snap_listing_publishers_first_step_accepts_the_release_branch_only(ref, confirm, passes):
    """The step's own script, run."""
    doc = yaml.safe_load((ROOT / ".github/workflows" / SNAP_LISTING).read_text(encoding="utf-8"))
    script = doc["jobs"]["push-metadata"]["steps"][0]["run"]
    env = {"PATH": "/usr/bin:/bin", "GITHUB_REF": ref, "CONFIRM": confirm}
    q = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
    assert (q.returncode == 0) is passes, (q.returncode, q.stdout)


def test_the_snap_listing_publishers_ref_check_cannot_be_skipped():
    doc = yaml.safe_load((ROOT / ".github/workflows" / SNAP_LISTING).read_text(encoding="utf-8"))
    assert list(doc["jobs"]) == ["push-metadata"]                       # a second job would not pass through the check
    job = doc["jobs"]["push-metadata"]
    first = job["steps"][0]
    assert "refs/heads/release/0.6.0" in first["run"] and not {"if", "continue-on-error", "env", "uses"} & set(first)
    assert not job.get("if") and not job.get("continue-on-error")
    assert job["env"] == {"CONFIRM": "${{ inputs.confirm }}"}
    # no later step runs after a failed one
    assert not any(re.search(r"always\(\)|failure\(\)|cancelled\(\)", str(s.get("if", ""))) for s in job["steps"])


@pytest.mark.parametrize("name,added", [
    ("report-qa-jobs.yml", 'run: gh api -X POST "repos/x/y/releases" -f tag_name=v1'),
    ("report-qa-jobs.yml", "token: ${{ secrets.RELEASE_TOKEN }}"),
    ("published-artifacts-acceptance.yml", "run: gh release create v1 dist/*"),
    ("tests.yml", "token: ${{ secrets.SNAPCRAFT_STORE_CREDENTIALS }}"),
    ("publication-privacy-watch.yml", "token: ${{ secrets.RELEASE_TOKEN }}"),
    ("publication-privacy-watch.yml", "run: gh release delete-asset v1 x"),
    ("publication-privacy-watch.yml", "run: python3 -I scripts/release/publish.py github --repo o/r --tag v1 f"),
    ("published-artifacts-acceptance.yml", "run: python3 -I scripts/release/publish.py r2 --bucket b f"),
])
def test_a_read_only_exception_does_not_cover_anything_that_writes(name, added):
    """Each exception, tried against the change it must still refuse."""
    text = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    doc["jobs"]["zz_added"] = {"runs-on": "ubuntu-latest", "steps": [
        {"run": added[5:]} if added.startswith("run: ") else {"uses": "actions/checkout@v4", "with": {"token": added[7:]}}]}
    changed = yaml.safe_dump(doc, sort_keys=False)
    try:
        found = read_only_exceptions(name, changed, violations(changed))
    except AssertionError:
        return                                                          # the exception itself refused it
    assert found, f"{name} would have been let through with: {added}"


def test_native_packaging_has_no_release_job_and_a_read_only_token():
    doc = yaml.safe_load((ROOT / ".github/workflows/native-packaging.yml").read_text(encoding="utf-8"))
    # appimage-sources, third-party-copies: workflow artifacts, never published here
    assert set(doc["jobs"]) == {"bundle", "appimage-sources", "third-party-copies", "acceptance-ubuntu"}
    assert doc[True if True in doc else "on"]["push"]["tags"] == ["v*"]          # build trigger unchanged
    assert doc["permissions"] == {"contents": "read"}
    text = (ROOT / ".github/workflows/native-packaging.yml").read_text(encoding="utf-8")
    assert "action-gh-release" not in "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def test_no_other_file_carries_a_release_publication_step():
    """Scripts and docs that a workflow might call: nothing in packaging/ publishes."""
    for p in (ROOT / "packaging").glob("*.sh"):
        assert not PUBLISH_COMMANDS.search(p.read_text(encoding="utf-8")), p.name


OLD_RELEASE_JOB = """
name: native-packaging
on:
  push:
    tags: ["v*"]
jobs:
  bundle:
    runs-on: ubuntu-24.04
    steps:
      - run: echo build
  release:
    needs: [bundle]
    if: startsWith(github.ref, 'refs/tags/v')
    runs-on: ubuntu-24.04
    permissions:
      contents: write
    steps:
      - name: Publish installers to the GitHub Release
        uses: softprops/action-gh-release@3bb12739c298aeb8a4eeaf626c5b8d85266b0e65  # v2
        with:
          files: release/*
"""


def test_the_detector_flags_the_v032_release_job():
    v = violations(OLD_RELEASE_JOB)
    assert any("job named 'release'" in x for x in v), v
    assert any("softprops/action-gh-release" in x for x in v), v
    assert any("write permission" in x for x in v), v
    assert any("gated on a tag ref" in x for x in v), v


def test_the_frozen_workflow_at_feeca065_is_flagged_when_available():
    r = subprocess.run(["git", "-C", str(ROOT), "show", "feeca065:.github/workflows/native-packaging.yml"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("feeca065 is not in this clone")
    assert violations(r.stdout), "the v0.3.2 workflow must be flagged"


@pytest.mark.parametrize("write", ["-X POST", "--method PATCH", "-f title=x", "-F body=@file", "--field a=b", "--raw-field a=b", "--input payload.json"])
def test_the_candidate_workflows_read_only_api_exception_is_lost_the_moment_a_call_can_write(write):
    """desktop-candidate-acceptance.yml may call `gh api` only to READ (the head commit of the packaging run). Give any one call a write flag and the guard must refuse."""
    name = "desktop-candidate-acceptance.yml"
    assert name in READ_ONLY_API_WORKFLOWS
    text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
    assert read_only_exceptions(name, text, []) == []                                                  # as it is: every call reads
    changed = text.replace('gh api "repos/$GITHUB_REPOSITORY/actions/runs/$RUN_ID"', f'gh api {write} "repos/$GITHUB_REPOSITORY/actions/runs/$RUN_ID"', 1)
    assert changed != text
    with pytest.raises(AssertionError, match="must only read"):
        read_only_exceptions(name, changed, [])
