"""The redevops-ts publisher stages, scans, signs and verifies by digest, and only then puts version tags on the verified digests.

Static, plus the tag rules of scripts/release/bundle_tags.py against a fake registry: nothing is contacted.
scripts/release/bundle_sign_rehearsal.py (CI: bundle-sign-rehearsal.yml) runs the same job against a loopback registry.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/release"))
import bundle_sign_rehearsal as rehearsal  # noqa: E402
import bundle_tags  # noqa: E402

PUBLISHER = ROOT / ".github/workflows/oci-redevops-ts.yml"
REHEARSAL = ROOT / ".github/workflows/bundle-sign-rehearsal.yml"
TEXT = PUBLISHER.read_text(encoding="utf-8")
DOC = yaml.safe_load(TEXT)
JOB = DOC["jobs"]["publish"]
STEPS = JOB["steps"]
ARTIFACT, PROJECTS = "ghcr.io/redevops-io/redevops-ts", "ghcr.io/redevops-io/redevops-projects"
BUNDLE_DIGEST, IMAGE_DIGEST = "${{ steps.bundle.outputs.digest }}", "${{ steps.build.outputs.digest }}"
STAGING = "${{ steps.vars.outputs.staging }}"
SHORT = "${{ steps.vars.outputs.short }}"
IDENTITY = f"https://github.com/redevops-io/agentic-os/.github/workflows/{PUBLISHER.name}@refs/heads/main"
ISSUER = "https://token.actions.githubusercontent.com"
ATTEST = "Attest the bundle artifact's build provenance"
VERSION_TAGS = [f"{PROJECTS}:bundle-${{TAG}}-{SHORT}", f"{PROJECTS}:bundle-${{TAG}}", f"{ARTIFACT}:${{TAG}}"]
PROMOTIONS = [f"{PROJECTS}@{IMAGE_DIGEST}={VERSION_TAGS[0]}", f"{PROJECTS}@{IMAGE_DIGEST}={VERSION_TAGS[1]}",
              f"{ARTIFACT}@{BUNDLE_DIGEST}={VERSION_TAGS[2]}"]


def step(name: str) -> dict:
    (found,) = [s for s in STEPS if s.get("name") == name]
    return found


def position(name: str) -> int:
    return STEPS.index(step(name))


def commands(run: str) -> list[str]:
    """The step's shell commands: continuation lines joined, comments and blank lines dropped."""
    joined = re.sub(r"\\\n\s*", "", run)
    return [line.strip() for line in joined.splitlines() if line.strip() and not line.strip().startswith("#")]


def verify_command(ref: str) -> str:
    return f'cosign verify "{ref}" --certificate-identity \'{IDENTITY}\' --certificate-oidc-issuer {ISSUER}'


def arguments(command: str) -> list[str]:
    return re.findall(r'"([^"]*)"', command)


# -- signing and verification --------------------------------------------------------------------------------------------------------------
def test_both_are_signed_by_digest_never_by_tag():
    assert commands(step(rehearsal.SIGN)["run"]) == [f'cosign sign --yes --recursive "{ARTIFACT}@{BUNDLE_DIGEST}"']
    assert commands(step(rehearsal.SIGN_IMAGE)["run"]) == [f'cosign sign --yes --recursive "{PROJECTS}@{IMAGE_DIGEST}"']
    for s in STEPS:
        for command in commands(str(s.get("run", ""))):
            if command.startswith("cosign "):
                assert re.search(r'"ghcr\.io/redevops-io/redevops-(ts|projects)@\$\{\{ steps\.(bundle|build)\.outputs\.digest \}\}"', command), command


def test_each_signature_is_verified_right_after_signing_with_the_exact_identity_and_issuer():
    assert position(rehearsal.SIGN) + 1 == position(rehearsal.VERIFY)
    assert position(rehearsal.SIGN_IMAGE) + 1 == position(rehearsal.VERIFY_IMAGE)
    assert commands(step(rehearsal.VERIFY)["run"]) == [verify_command(f"{ARTIFACT}@{BUNDLE_DIGEST}")]
    assert commands(step(rehearsal.VERIFY_IMAGE)["run"]) == [verify_command(f"{PROJECTS}@{IMAGE_DIGEST}")]


def test_a_failed_step_ends_the_run():
    assert "continue-on-error" not in JOB and "defaults" not in JOB and "defaults" not in DOC
    for s in STEPS:
        if not str(s.get("name", "")).startswith("Vulnerability scan report"):
            assert not {"if", "continue-on-error", "shell"} & set(s), s.get("name") or s.get("uses")
    for name in (rehearsal.SIGN, rehearsal.VERIFY, rehearsal.SIGN_IMAGE, rehearsal.VERIFY_IMAGE, rehearsal.PROMOTE, rehearsal.POST,
                 rehearsal.PRIVACY, rehearsal.OVERWRITE):
        for command in commands(step(name)["run"]):
            assert not re.search(r"\|\||&&|;|\||&\s*$|\bset \+e\b", command), command


def test_the_artifact_gets_the_same_provenance_attestation_as_the_image():
    attest = step(ATTEST)
    (image,) = [s for s in STEPS if str(s.get("uses", "")).startswith("actions/attest-build-provenance@") and s is not attest]
    assert attest["uses"] == image["uses"]
    assert attest["with"] == {"subject-name": ARTIFACT, "subject-digest": BUNDLE_DIGEST, "push-to-registry": True}
    assert position(rehearsal.VERIFY) < STEPS.index(attest) < position(rehearsal.PROMOTE)


# -- staging and promotion -----------------------------------------------------------------------------------------------------------------
def test_the_staging_tag_is_named_as_such_and_is_all_that_is_pushed_before_promotion():
    vars_step = next(s for s in STEPS if s.get("id") == "vars")
    assert 'echo "staging=staging-${TAG}-run${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"' in vars_step["run"]
    builds = [s for s in STEPS if str(s.get("uses", "")).startswith("docker/build-push-action@")]
    assert [s["with"]["tags"].strip().splitlines() for s in builds] == [[f"{PROJECTS}:{STAGING}"]] * 2
    publish = commands(step(rehearsal.PUBLISH)["run"])
    assert publish == [f'docker compose -f compose.bundle.yml publish --app --resolve-image-digests -y "{ARTIFACT}:{STAGING}"']
    assert step(rehearsal.RESOLVE)["env"] == {"STAGING_REF": f"{ARTIFACT}:{STAGING}"}
    # before promotion, a version tag is named by the guard that refuses an existing one, and by nothing that writes
    for s in STEPS[:position(rehearsal.PROMOTE)]:
        if s.get("name") == rehearsal.OVERWRITE:
            continue
        said = str(s.get("run", "")) + str((s.get("with") or {}).get("tags", ""))
        assert not re.search(r"redevops-(ts|projects):(\$\{TAG\}|\$\{\{ env\.TAG|bundle-)", said), s.get("name")


def test_the_artifact_pins_the_verified_image_digest():
    for name in (rehearsal.RENDER, rehearsal.PUBLISH):
        assert step(name)["env"]["PROJECTS_IMAGE_TAG"] == f"bundle-${{{{ env.TAG }}}}-{SHORT}@{IMAGE_DIGEST}"
    assert position(rehearsal.VERIFY_IMAGE) < position(rehearsal.RENDER)


def test_overwriting_is_refused_before_staging_and_again_at_promotion():
    first_push = min(i for i, s in enumerate(STEPS) if str(s.get("uses", "")).startswith("docker/build-push-action@"))
    assert position(rehearsal.OVERWRITE) < first_push
    (guard,) = commands(step(rehearsal.OVERWRITE)["run"])
    assert guard.startswith("python3 -I scripts/release/bundle_tags.py absent") and arguments(guard) == VERSION_TAGS
    (promote,) = commands(step(rehearsal.PROMOTE)["run"])
    assert promote.startswith("python3 -I scripts/release/bundle_tags.py promote") and arguments(promote) == PROMOTIONS
    assert arguments(promote)[-1].endswith(f"={ARTIFACT}:${{TAG}}"), "the bundle's own version tag is written last"


def test_after_promotion_the_tags_and_both_signatures_are_checked_again():
    assert position(rehearsal.PROMOTE) + 1 == position(rehearsal.POST)
    check, image, artifact = commands(step(rehearsal.POST)["run"])
    assert check.startswith("python3 -I scripts/release/bundle_tags.py check") and arguments(check) == PROMOTIONS
    assert [image, artifact] == [verify_command(f"{PROJECTS}@{IMAGE_DIGEST}"), verify_command(f"{ARTIFACT}@{BUNDLE_DIGEST}")]


def test_promotion_only_follows_signing_verification_and_attestation_of_both():
    attests = [i for i, s in enumerate(STEPS) if str(s.get("uses", "")).startswith("actions/attest-build-provenance@")]
    assert len(attests) == 2 and max(attests) < position(rehearsal.PROMOTE)
    assert max(position(rehearsal.VERIFY), position(rehearsal.VERIFY_IMAGE)) < position(rehearsal.PROMOTE)
    writers = [s.get("name") for s in STEPS if re.search(r"\bcrane (tag|push|copy|cp)\b|bundle_tags\.py promote|imagetools create", str(s.get("run", "")))]
    assert writers == [rehearsal.PROMOTE]


def test_crane_is_installed_from_a_pinned_release_with_its_checksum():
    (install,) = [s for s in STEPS if str(s.get("name", "")).startswith("Install crane")]
    assert re.fullmatch(r"[0-9a-f]{64}", install["env"]["CRANE_SHA256"])
    assert "releases/download/v0.22.1/go-containerregistry_Linux_x86_64.tar.gz" in install["run"]
    assert install["run"].index("sha256sum -c -") < install["run"].index("tar -xzf")
    assert STEPS.index(install) < position(rehearsal.OVERWRITE)


# -- the smoke test of the staged bundle -------------------------------------------------------------------------------------------------
def test_the_staged_bundle_is_smoke_tested_by_digest_before_any_version_tag_exists():
    attests = [i for i, s in enumerate(STEPS) if str(s.get("uses", "")).startswith("actions/attest-build-provenance@")]
    assert max(position(rehearsal.VERIFY), *attests) < position(rehearsal.SMOKE) < position(rehearsal.PROMOTE)
    assert [s.get("name") for s in STEPS if "bundle-bootstrap.sh" in str(s.get("run", ""))] == [rehearsal.SMOKE]
    smoke = step(rehearsal.SMOKE)
    assert smoke["env"] == {"STAGED": f"oci://{ARTIFACT}@{BUNDLE_DIGEST}"} and smoke["working-directory"] == "deploy/combined"
    assert not {"if", "continue-on-error", "shell"} & set(smoke) and not re.search(r"\|\||set \+e|&\s*$", smoke["run"], re.M)
    run = commands(smoke["run"])
    assert run[-2:] == ['BUNDLE_COMPOSE="docker compose -f ${STAGED} --project-directory . --env-file .env.bundle" ./bundle-bootstrap.sh',
                        'docker compose -f "${STAGED}" --project-directory . --env-file .env.bundle down -v']
    assert "oci://" not in smoke["run"], "no reference but the verified digest"
    assert f"PROJECTS_IMAGE_TAG=bundle-${{TAG}}-{SHORT}@{IMAGE_DIGEST}/" in smoke["run"]


def test_the_bootstrap_script_uses_the_compose_command_it_is_given_for_everything():
    """The smoke step relies on it: a compose call that bypassed BUNDLE_COMPOSE would load the version tag, which does not exist yet."""
    text = (ROOT / "deploy/combined/bundle-bootstrap.sh").read_text(encoding="utf-8")
    code = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    assert 'COMPOSE="${BUNDLE_COMPOSE:-docker compose -f oci://${BUNDLE_REF} --project-directory . --env-file .env.bundle}"' in code
    direct = [line for line in code if "docker compose" in line and not line.startswith(('COMPOSE="${BUNDLE_COMPOSE', "echo "))]
    assert all(line.count("docker compose") == line.count("docker compose version") for line in direct), direct
    assert [line for line in code if line.startswith("$COMPOSE up")], "the stack is started through $COMPOSE"


# -- the privacy gate ----------------------------------------------------------------------------------------------------------------------
def test_both_published_files_are_scanned_before_the_publish_and_proven_to_be_what_was_published():
    assert position(rehearsal.RENDER) < position(rehearsal.PRIVACY) < position(rehearsal.PUBLISH)
    assert step(rehearsal.RENDER)["env"] == step(rehearsal.PUBLISH)["env"], "the preview is made with the publish step's variables"
    assert "config --lock-image-digests" in step(rehearsal.RENDER)["run"] and "--profile '*'" in step(rehearsal.RENDER)["run"]
    gate = step(rehearsal.PRIVACY)
    assert commands(gate["run"]) == ['python3 -I scripts/release/privacy_scan.py scan --require-denylist deploy/combined/compose.bundle.yml '
                                     '"$RUNNER_TEMP/bundle-gate/image-digests.yaml"']
    assert gate["env"] == {"PRIVACY_DENYLIST": "${{ secrets.PRIVACY_DENYLIST }}", "PRIVACY_PUBLIC_EMAILS": "${{ vars.PRIVACY_PUBLIC_EMAILS }}"}
    resolve = step(rehearsal.RESOLVE)["run"]
    assert '"deploy/combined/compose.bundle.yml"' in resolve and '"/bundle-gate/image-digests.yaml"' in resolve
    assert "holds != scanned" in resolve and "sys.exit(" in resolve and "sha256:[0-9a-f]{64}" in resolve


# -- the guards and the authority ----------------------------------------------------------------------------------------------------------
def test_the_publisher_keeps_its_guards():
    triggers = DOC.get(True, DOC.get("on"))
    assert set(triggers) == {"workflow_dispatch"}
    assert all(triggers["workflow_dispatch"]["inputs"][k]["required"] for k in ("bundle_tag", "confirm"))
    first = STEPS[0]
    assert first["name"] == rehearsal.GUARD
    assert '[ "$CONFIRM" = "PUBLISH $TAG" ] || {' in first["run"] and '[ "$GITHUB_REF" = "refs/heads/main" ] || {' in first["run"]
    assert DOC["concurrency"] == {"group": "oci-redevops-ts", "cancel-in-progress": False}


def test_no_permission_was_added_and_nothing_is_deleted():
    assert DOC["permissions"] == {"contents": "read"} and list(DOC["jobs"]) == ["qualify", "publish"]
    assert JOB["permissions"] == {"contents": "read", "packages": "write", "id-token": "write", "attestations": "write"}
    assert not re.search(r"contents\s*:\s*write|write-all", TEXT)
    code = "\n".join(line for line in TEXT.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"crane delete|DELETE|delete-package", code)
    # `gh api` is for the read-only qualify job alone (it holds no publishing permission); the publishing job makes no API call
    qualify = DOC["jobs"]["qualify"]
    assert qualify["permissions"] == {"contents": "read", "checks": "read"} and "environment" not in qualify and JOB["needs"] == "qualify"
    assert not re.search(r"gh\s+api\b|-X\s+(POST|PUT|PATCH|DELETE)", "\n".join(str(s.get("run", "")) for s in STEPS))


# -- the tag rules, against a fake registry ------------------------------------------------------------------------------------------------
ONE, TWO = "sha256:" + "1" * 64, "sha256:" + "2" * 64
REPO = "127.0.0.1:5000/r/ts"


class FakeCrane:
    def __init__(self, tags=None, broken=None, fail_tags=0, silent=False):
        self.tags, self.broken, self.fail_tags, self.silent = dict(tags or {}), broken, fail_tags, silent
        self.written: list[str] = []

    def __call__(self, command, ref, *rest):
        done = subprocess.CompletedProcess([command, ref, *rest], 0, "", "")
        if command == "digest":
            if self.broken:
                done.returncode, done.stderr = 1, self.broken
            elif ref in self.tags:
                done.stdout = self.tags[ref] + "\n"
            else:
                done.returncode, done.stderr = 1, "Error: GET https://x: MANIFEST_UNKNOWN: manifest unknown"
            return done
        assert command == "tag"
        source, name = ref, rest[0]
        repo, digest = source.split("@")
        self.written.append(name)
        if self.fail_tags:
            self.fail_tags -= 1
            done.returncode, done.stderr = 1, "Error: 502"
        elif not self.silent:
            self.tags[f"{repo}:{name}"] = digest
        return done


@pytest.fixture
def fake(monkeypatch):
    def install(**kwargs) -> FakeCrane:
        registry = FakeCrane(**kwargs)
        monkeypatch.setattr(bundle_tags, "crane", registry)
        monkeypatch.setattr(bundle_tags, "PAUSE", 0)
        return registry
    return install


def run(*argv: str) -> int:
    return bundle_tags.main(list(argv))


@pytest.mark.parametrize("answer", ["Error: UNAUTHORIZED: authentication required", "Error: GET https://ghcr.io/token: DENIED: requested access",
                                    "Error: dial tcp: connection refused", "Error: unexpected status code 500", ""])
def test_a_tag_is_only_free_when_the_registry_says_it_does_not_exist(fake, answer, capsys):
    fake(broken=answer or "boom")
    assert run("absent", f"{REPO}:1.0.0") == 1 and "treated as existing" in capsys.readouterr().err


def test_an_existing_tag_is_refused(fake):
    fake(tags={f"{REPO}:1.0.0": ONE})
    assert run("absent", f"{REPO}:0.9.9", f"{REPO}:1.0.0") == 1
    assert run("absent", f"{REPO}:0.9.9") == 0


def test_promotion_changes_nothing_when_any_target_holds_another_digest(fake):
    registry = fake(tags={f"{REPO}:b": TWO})
    assert run("promote", f"{REPO}@{ONE}={REPO}:a", f"{REPO}@{ONE}={REPO}:b") == 1
    assert registry.written == [] and registry.tags == {f"{REPO}:b": TWO}


def test_promotion_tags_in_order_leaves_a_tag_that_already_holds_the_digest_and_retries(fake):
    registry = fake(tags={f"{REPO}:a": ONE}, fail_tags=2)
    assert run("promote", f"{REPO}@{ONE}={REPO}:a", f"{REPO}@{ONE}={REPO}:b", f"{REPO}@{TWO}={REPO}:c") == 0
    assert registry.written == ["b", "b", "b", "c"] and registry.tags[f"{REPO}:c"] == TWO


@pytest.mark.parametrize("kwargs", [{"fail_tags": 3}, {"silent": True}])
def test_promotion_fails_when_the_tag_does_not_end_up_on_the_digest(fake, kwargs):
    registry = fake(**kwargs)
    assert run("promote", f"{REPO}@{ONE}={REPO}:a", f"{REPO}@{ONE}={REPO}:b") == 1
    assert "b" not in registry.written, "nothing after the failed tag is written"


def test_check_fails_unless_every_tag_holds_its_digest(fake):
    fake(tags={f"{REPO}:a": ONE, f"{REPO}:b": TWO})
    assert run("check", f"{REPO}@{ONE}={REPO}:a") == 0
    assert run("check", f"{REPO}@{ONE}={REPO}:a", f"{REPO}@{ONE}={REPO}:b") == 1
    assert run("check", f"{REPO}@{ONE}={REPO}:missing") == 1


@pytest.mark.parametrize("pair", [f"{REPO}:x={REPO}:a", f"{REPO}@{ONE}=other/repo:a", f"{REPO}@sha256:12={REPO}:a", f"{REPO}@{ONE}={REPO}"])
def test_only_a_digest_can_be_promoted_within_its_own_repository(fake, pair):
    registry = fake()
    assert run("promote", pair) == 1 and registry.written == []


# -- the rehearsal and the documentation ---------------------------------------------------------------------------------------------------
def test_the_rehearsal_runs_on_pull_requests_and_cannot_publish():
    text = REHEARSAL.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    triggers = doc.get(True, doc.get("on"))
    assert set(triggers) == {"pull_request"}
    assert {".github/workflows/oci-redevops-ts.yml", "deploy/combined/compose.bundle.yml", "scripts/release/bundle_sign_rehearsal.py",
            "scripts/release/bundle_tags.py", "scripts/release/privacy_scan.py", "deploy/combined/bundle-bootstrap.sh",
            "deploy/combined/.env.bundle.example"} <= set(triggers["pull_request"]["paths"])
    assert doc["permissions"] == {"contents": "read"} and all("permissions" not in j for j in doc["jobs"].values())
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"secrets\.|github\.token|docker/login-action|ghcr\.io|:\s*write", code)


def test_the_rehearsal_uses_the_tool_versions_the_publisher_pins():
    other = yaml.safe_load(REHEARSAL.read_text(encoding="utf-8"))["jobs"]["rehearsal"]["steps"]

    def installer(steps):
        (found,) = [(s["uses"], s.get("with")) for s in steps if str(s.get("uses", "")).startswith("sigstore/cosign-installer@")]
        return found

    def install(steps, what):
        (found,) = [(s.get("env"), s["run"]) for s in steps if str(s.get("name", "")).startswith(what)]
        return found

    assert installer(other) == installer(STEPS)
    for what in ("Install the Compose CLI plugin", "Install crane"):
        assert install(other, what) == install(STEPS, what)


def test_the_rehearsal_finds_every_step_it_runs():
    workflow = rehearsal.Workflow(PUBLISHER)
    assert list(workflow.steps) and workflow.pinned("docker/compose") == "5.7.0" and workflow.pinned("google/go-containerregistry") == "0.22.1"


@pytest.mark.parametrize("address", ["ghcr.io", "ghcr.io:443", "10.0.0.5:5000", "127.0.0.1.example.com:5000", "localhost:5000"])
def test_the_rehearsal_refuses_a_registry_that_is_not_loopback(address):
    with pytest.raises(rehearsal.Failed):
        rehearsal.Registry(address)


def test_the_documented_verification_names_the_identity_the_workflow_verifies():
    readme = (ROOT / "deploy/combined/README.md").read_text(encoding="utf-8")
    assert f"--certificate-identity '{IDENTITY}'" in readme and f"--certificate-oidc-issuer {ISSUER}" in readme
    assert "start with the next version published" in readme
    assert "`staging-`" in readme and "not a release" in readme
