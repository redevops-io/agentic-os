"""The single-pull bundle artifact is signed by digest, verified in the run that signs it, and attested; the publisher's guards stay.

Static: nothing is run or contacted. scripts/release/bundle_sign_rehearsal.py (CI: bundle-sign-rehearsal.yml) executes the same steps
against a loopback registry.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/release"))
import bundle_sign_rehearsal as rehearsal  # noqa: E402

PUBLISHER = ROOT / ".github/workflows/oci-redevops-ts.yml"
REHEARSAL = ROOT / ".github/workflows/bundle-sign-rehearsal.yml"
TEXT = PUBLISHER.read_text(encoding="utf-8")
DOC = yaml.safe_load(TEXT)
JOB = DOC["jobs"]["publish"]
STEPS = JOB["steps"]
ARTIFACT = "ghcr.io/redevops-io/redevops-ts"
BY_DIGEST = ARTIFACT + "@${{ steps.bundle.outputs.digest }}"
IDENTITY = f"https://github.com/redevops-io/agentic-os/.github/workflows/{PUBLISHER.name}@refs/heads/main"
ISSUER = "https://token.actions.githubusercontent.com"
ATTEST = "Attest the bundle artifact's build provenance"


def step(name: str) -> dict:
    (found,) = [s for s in STEPS if s.get("name") == name]
    return found


def position(name: str) -> int:
    return STEPS.index(step(name))


def commands(run: str) -> list[str]:
    """The step's shell commands: continuation lines joined, comments and blank lines dropped."""
    joined = re.sub(r"\\\n\s*", "", run)
    return [line.strip() for line in joined.splitlines() if line.strip() and not line.strip().startswith("#")]


def test_the_bundle_artifact_is_signed_by_digest_never_by_tag():
    assert commands(step(rehearsal.SIGN)["run"]) == [f'cosign sign --yes --recursive "{BY_DIGEST}"']
    for s in STEPS:
        for command in commands(str(s.get("run", ""))):
            if command.startswith("cosign "):
                assert re.search(r'"ghcr\.io/redevops-io/redevops-(ts|projects)@\$\{\{ steps\.(bundle|build)\.outputs\.digest \}\}"', command), command


def test_the_digest_is_read_once_after_the_publish_and_bound_to_the_checked_out_compose_file():
    resolve = step(rehearsal.RESOLVE)
    run = resolve["run"]
    assert resolve["id"] == "bundle" and run.count(f"{ARTIFACT}:${{TAG}}") == 1 and "sha256:[0-9a-f]{64}" in run
    assert 'open("deploy/combined/compose.bundle.yml", "rb")' in run and "application/vnd.docker.compose.project" in run
    assert "sys.exit(" in run and "|| true" not in run
    assert [s.get("name") for s in STEPS if "steps.bundle.outputs.digest" not in str(s) and f"{ARTIFACT}@" in str(s)] == [rehearsal.RESOLVE]


def test_the_signature_is_verified_after_signing_with_the_exact_identity_and_issuer():
    assert position(rehearsal.SIGN) + 1 == position(rehearsal.VERIFY)
    assert commands(step(rehearsal.VERIFY)["run"]) == [
        f'cosign verify "{BY_DIGEST}" --certificate-identity \'{IDENTITY}\' --certificate-oidc-issuer {ISSUER}']


def test_a_failed_signature_check_fails_the_run():
    assert "continue-on-error" not in JOB and "defaults" not in JOB and "defaults" not in DOC
    for name in (rehearsal.RESOLVE, rehearsal.SIGN, rehearsal.VERIFY, ATTEST):
        s = step(name)
        assert not {"if", "continue-on-error", "shell"} & set(s), name
    for name in (rehearsal.SIGN, rehearsal.VERIFY):
        (command,) = commands(step(name)["run"])
        assert not re.search(r"\|\||&&|;|\||&\s*$|\bset \+e\b", command), command
    # no later step runs after a failure and announces the bundle
    for s in STEPS[position(rehearsal.VERIFY) + 1:]:
        assert "always()" not in str(s.get("if", "")) and "failure()" not in str(s.get("if", "")), s.get("name")


def test_the_artifact_gets_the_same_provenance_attestation_as_the_image():
    attest = step(ATTEST)
    (image,) = [s for s in STEPS if str(s.get("uses", "")).startswith("actions/attest-build-provenance@") and s is not attest]
    assert attest["uses"] == image["uses"]
    assert attest["with"] == {"subject-name": ARTIFACT, "subject-digest": "${{ steps.bundle.outputs.digest }}", "push-to-registry": True}


def test_the_order_is_publish_resolve_sign_verify_attest_then_the_smoke_test_and_record():
    smoke = next(i for i, s in enumerate(STEPS) if str(s.get("name", "")).startswith("Smoke test"))
    order = [position(rehearsal.OVERWRITE), position(rehearsal.PUBLISH), position(rehearsal.RESOLVE), position(rehearsal.SIGN),
             position(rehearsal.VERIFY), position(ATTEST), smoke, position(rehearsal.RECORD)]
    assert order == sorted(order)
    assert BY_DIGEST in step(rehearsal.RECORD)["run"].replace("\\`", "")


def test_the_publisher_keeps_its_guards():
    triggers = DOC.get(True, DOC.get("on"))
    assert set(triggers) == {"workflow_dispatch"}
    assert all(triggers["workflow_dispatch"]["inputs"][k]["required"] for k in ("bundle_tag", "confirm"))
    first = STEPS[0]
    assert first["name"] == rehearsal.GUARD and "if" not in first
    assert '[ "$CONFIRM" = "PUBLISH $TAG" ] || {' in first["run"] and '[ "$GITHUB_REF" = "refs/heads/main" ] || {' in first["run"]
    refuse = step(rehearsal.OVERWRITE)
    assert f'"{ARTIFACT}:${{TAG}}"' in refuse["run"] and '"ghcr.io/redevops-io/redevops-projects:bundle-${TAG}"' in refuse["run"]
    assert "already exists; tags are never moved\"; exit 1" in refuse["run"] and not {"if", "continue-on-error"} & set(refuse)


def test_signing_adds_no_permission():
    assert DOC["permissions"] == {"contents": "read"} and list(DOC["jobs"]) == ["publish"]
    assert JOB["permissions"] == {"contents": "read", "packages": "write", "id-token": "write", "attestations": "write"}
    assert not re.search(r"contents\s*:\s*write|write-all", TEXT)


def test_the_rehearsal_runs_on_pull_requests_and_cannot_publish():
    text = REHEARSAL.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    triggers = doc.get(True, doc.get("on"))
    assert set(triggers) == {"pull_request"}
    assert {".github/workflows/oci-redevops-ts.yml", "deploy/combined/compose.bundle.yml",
            "scripts/release/bundle_sign_rehearsal.py"} <= set(triggers["pull_request"]["paths"])
    assert doc["permissions"] == {"contents": "read"} and all("permissions" not in j for j in doc["jobs"].values())
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"secrets\.|github\.token|docker/login-action|ghcr\.io|:\s*write", code)


def test_the_rehearsal_uses_the_tool_versions_the_publisher_pins():
    other = yaml.safe_load(REHEARSAL.read_text(encoding="utf-8"))["jobs"]["rehearsal"]["steps"]

    def installer(steps):
        (found,) = [(s["uses"], s.get("with")) for s in steps if str(s.get("uses", "")).startswith("sigstore/cosign-installer@")]
        return found

    def compose(steps):
        (found,) = [s["run"] for s in steps if str(s.get("name", "")).startswith("Install the Compose CLI plugin")]
        return found

    assert installer(other) == installer(STEPS) and compose(other) == compose(STEPS)


def test_the_rehearsal_finds_every_step_it_runs():
    assert list(rehearsal.Workflow(PUBLISHER).steps) and rehearsal.Workflow(PUBLISHER).pinned_compose() == "5.7.0"


@pytest.mark.parametrize("address", ["ghcr.io", "ghcr.io:443", "10.0.0.5:5000", "127.0.0.1.example.com:5000", "localhost:5000"])
def test_the_rehearsal_refuses_a_registry_that_is_not_loopback(address):
    with pytest.raises(rehearsal.Failed):
        rehearsal.Registry(address)


def test_the_documented_verification_names_the_identity_the_workflow_verifies():
    readme = (ROOT / "deploy/combined/README.md").read_text(encoding="utf-8")
    assert f"--certificate-identity '{IDENTITY}'" in readme and f"--certificate-oidc-issuer {ISSUER}" in readme
    assert "start with the next version published" in readme
