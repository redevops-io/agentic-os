"""The public community suite images (Dockerfile.suite, .github/workflows/oci-suite-release.yml, scripts/check_suite_public.py).

One image per domain suite of agentic_os/suites.py, built from this repository and public dependencies only, published by a
workflow that is dispatch-only, gated on a release tag contained in main, scanned, signed, attested and multi-arch. Static
checks: nothing is built, pushed or contacted.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest
import yaml

from agentic_os.suites import DOMAIN_SUITES

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "oci-suite-release.yml"
DOCKERFILE = ROOT / "Dockerfile.suite"


def _checker():
    spec = importlib.util.spec_from_file_location("check_suite_public", ROOT / "scripts" / "check_suite_public.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _job():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["images"]


def test_one_image_per_domain_suite_named_rails_suite():
    matrix = _job()["strategy"]["matrix"]["include"]
    assert {(m["name"], m["suite"]) for m in matrix} == {(f"rails-suite-{s.name}", s.name) for s in DOMAIN_SUITES}


def test_the_publisher_is_allowlisted_and_dispatch_only_with_a_typed_confirmation():
    from tests.test_workflow_no_publish import PUBLISH_ALLOWED_WORKFLOWS
    assert WORKFLOW.name in PUBLISH_ALLOWED_WORKFLOWS
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    triggers = doc.get(True, doc.get("on"))
    assert set(triggers) == {"workflow_dispatch"} and "confirm" in triggers["workflow_dispatch"]["inputs"]
    assert doc["permissions"] == {"contents": "read"}


def test_the_publisher_builds_only_a_qualified_tag_contained_in_main_and_overwrites_nothing():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert '[ "$GITHUB_REF" = "refs/tags/$REF" ]' in text and '[ "$CONFIRM" = "PUBLISH $REF" ]' in text
    assert 'git merge-base --is-ancestor "$COMMIT" origin/main' in text and "Refuse to overwrite an existing tag" in text
    assert "contents: write" not in text
    doc = yaml.safe_load(text)
    assert doc["jobs"]["images"]["needs"] == "qualify" and doc["jobs"]["images"]["environment"] == "release"
    assert doc["jobs"]["qualify"]["permissions"] == {"contents": "read", "checks": "read"}


def test_the_publisher_gates_scans_signs_attests_and_ships_both_architectures():
    steps = _job()["steps"]
    runs = [str(s.get("run", "")) for s in steps]
    uses = [str(s.get("uses", "")) for s in steps]
    builds = [s for s in steps if str(s.get("uses", "")).startswith("docker/build-push-action@")]
    assert len(builds) == 2
    for b in builds:
        w = b["with"]
        assert w["file"] == "Dockerfile.suite" and w["platforms"] == "linux/amd64,linux/arm64"
        assert "SUITE=${{ matrix.suite }}" in w["build-args"]
    gate, push = builds
    assert gate["with"]["outputs"].startswith("type=oci,") and "push=true" in push["with"]["outputs"]
    assert push["with"]["sbom"] is True and push["with"]["provenance"] == "mode=max"
    order = [i for i, r in enumerate(runs) if "check_suite_public.py" in r] + \
            [i for i, r in enumerate(runs) if "image_gate.py scan-layout" in r] + \
            [steps.index(push)] + \
            [i for i, r in enumerate(runs) if "image_gate.py verify-pushed" in r] + \
            [i for i, r in enumerate(runs) if r.startswith("cosign sign --yes --recursive")] + \
            [i for i, u in enumerate(uses) if u.startswith("actions/attest-build-provenance@")]
    assert len(order) == 6 and order == sorted(order), "check, scan, push, verify, sign, attest must run in that order"
    assert any("cosign verify" in r and "gh attestation verify" in r for r in runs)
    for u in uses:
        if u:
            assert re.search(r"@[0-9a-f]{40}$", u), f"{u}: actions are pinned by commit"


def test_the_publisher_fails_unless_the_pushed_digest_is_pullable_anonymously():
    steps = _job()["steps"]
    names = [str(s.get("name", "")) for s in steps]
    i = next(i for i, n in enumerate(names) if "anyone can pull the image without credentials" in n)
    run = steps[i]["run"]
    assert i > next(j for j, n in enumerate(names) if n.startswith("Post-condition - the registry holds the built digest"))
    assert "env -i" in run and "curl -q" in run and "https://ghcr.io/token?" in run and "/manifests/${DIGEST}" in run
    assert '[ "$code" != 200 ]' in run and "exit 1" in run and "not public" in run
    assert "secrets." not in run and "GH_TOKEN" not in run and "env" not in steps[i]          # no credential reaches the check
    assert not re.search(r"(?i)visibility\s*[=:]|/visibility|packages/.*/versions", WORKFLOW.read_text(encoding="utf-8")), "never changes visibility"


def test_the_dockerfile_installs_the_kernel_from_the_checkout_and_copies_only_the_suite():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "COPY agentic_os ./agentic_os" in text and "pip install --no-cache-dir ." in text
    assert "COPY --from=select /out/apps /app/apps" in text
    assert "from agentic_os.suites import DOMAIN_SUITES" in text and '"test_*.py"' in text
    assert not re.search(r"git\+https?://|archive/v\d", text), "the kernel comes from the checkout, never from a tag download"


def test_the_public_check_passes_on_this_tree():
    chk = _checker()
    suites = chk._suites()
    assert set(suites) == {s.name for s in DOMAIN_SUITES}
    for s in DOMAIN_SUITES:
        assert suites[s.name].apps == s.apps
    errors = [e for name in suites for e in chk.check_suite(name, suites[name])]
    assert errors + chk.check_kernel_dependencies() + chk.check_dockerfile() == []


def test_video_ad_is_in_no_suite():
    assert not [s.name for s in DOMAIN_SUITES if "video-ad" in s.apps]
    assert "video-ad" in _checker().EXCLUDED_APPS


def test_the_check_refuses_an_excluded_app_and_a_private_import(tmp_path, monkeypatch):
    chk = _checker()
    apps = tmp_path / "apps"
    for name in ("_suite-server", "good", "video-ad"):
        (apps / name).mkdir(parents=True)
    (apps / "good" / "core.py").write_text("import httpx\nfrom agentic_os.app_kit import x\nfrom . import y\nimport json\n")
    (apps / "good" / "test_core.py").write_text("import anything_in_a_test\n")
    (apps / "good" / "seed.py").write_text("import frappe\n")
    monkeypatch.setattr(chk, "APPS", apps)
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    assert chk.check_suite("ok", chk._Suite("ok", ("good",))) == []
    (apps / "good" / "engine.py").write_text("from some_private_engine import render\n")
    errs = chk.check_suite("bad", chk._Suite("bad", ("good", "video-ad", "missing")))
    assert any("some_private_engine" in e for e in errs)
    assert any("video-ad" in e and "excluded" in e for e in errs)
    assert any("missing" in e and "not an app" in e for e in errs)


def test_the_check_refuses_a_dependency_from_an_unlisted_repository(tmp_path, monkeypatch):
    chk = _checker()
    (tmp_path / "pyproject.toml").write_text('[project]\nname="x"\ndependencies=["a @ git+https://github.com/example-org/not-listed.git@v1.0.0", "b>=1"]\n')
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    errs = chk.check_kernel_dependencies()
    assert len(errs) == 1 and "not-listed" in errs[0]


@pytest.mark.parametrize("line", ["FROM python:3.12-slim AS kernel", "RUN pip install https://example.invalid/pkg.tar.gz",
                                  "RUN --mount=type=secret,id=t true", "RUN docker login ghcr.io"])
def test_the_check_refuses_an_unpinned_base_a_url_install_or_a_credential(tmp_path, monkeypatch, line):
    assert _dockerfile_errors(tmp_path, monkeypatch, extra=line)


def _dockerfile_errors(tmp_path, monkeypatch, extra="", edit=None):
    """Run the Dockerfile check on a copy of Dockerfile.suite with `extra` appended (or `edit` applied)."""
    chk = _checker()
    text = DOCKERFILE.read_text(encoding="utf-8")
    if edit:
        changed = edit(text)
        assert changed != text, "the mutation must change the file"
        text = changed
    (tmp_path / "Dockerfile").write_text((ROOT / "Dockerfile").read_text(encoding="utf-8"))
    (tmp_path / "Dockerfile.suite").write_text(text + ("\n" + extra + "\n" if extra else ""))
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    return chk.check_dockerfile()


def test_the_dockerfile_check_passes_on_an_unchanged_copy(tmp_path, monkeypatch):
    assert _dockerfile_errors(tmp_path, monkeypatch) == []


# Each case is a way to bring private content into a suite image that a review found the first version of the check let through.
# Every one must now fail. (`private-engine` stands for any repository or image that is not public.)
PRIVATE_IMAGE = "ghcr.io/redevops-io/private-engine:1"


@pytest.mark.parametrize("extra", [
    f"COPY --from={PRIVATE_IMAGE} /app /app/ent",                                                   # copy a layer out of a private image
    f"RUN --mount=type=bind,from={PRIVATE_IMAGE},target=/s cp -r /s /app/s",                        # mount a private image during a RUN
    "RUN pip install \\\n    git+https://github.com/redevops-io/private-engine.git",               # the URL on a continuation line
    "ADD --checksum=sha256:00 https://github.com/redevops-io/private-engine/archive/main.tar.gz /x", # ADD with a flag before the URL
    "add https://example.invalid/x.tar.gz /x",                                                      # ADD in lower case
    "RUN curl -fsSL https://raw.githubusercontent.com/redevops-io/private-engine/main/x.py -o /app/x.py",
    "RUN wget -q -O /app/x.py https://example.invalid/x.py",
    "RUN git clone git@github.com:redevops-io/private-engine.git /app/x",
    "RUN pip install --no-cache-dir --extra-index-url https://example.invalid/simple private-engine",
    "RUN pip install --no-cache-dir private-engine",                                                # a package that is not on the list
    "ENV PIP_INDEX_URL=https://example.invalid/simple",                                             # redirect every later pip install
    "RUN --network=host true",
    "ONBUILD RUN true",
], ids=lambda x: x.split("\n")[0][:60])
def test_the_dockerfile_check_refuses_every_known_bypass(tmp_path, monkeypatch, extra):
    assert _dockerfile_errors(tmp_path, monkeypatch, extra=extra)


@pytest.mark.parametrize("edit", [
    lambda t: t.replace("pip install --no-cache-dir . ", "pip install --no-cache-dir .[optional] "),       # optional dependencies
    lambda t: re.sub(r"(FROM python:3\.12-slim@sha256:)[0-9a-f]{64}", r"\g<1>" + "0" * 64, t, count=1),      # any other base digest
    lambda t: t.replace("FROM python:3.12-slim@", "FROM --platform=linux/amd64 python:3.12-slim@", 1),
], ids=["pip-extras", "other-base-digest", "from-flag"])
def test_the_dockerfile_check_refuses_extras_and_another_base(tmp_path, monkeypatch, edit):
    assert _dockerfile_errors(tmp_path, monkeypatch, edit=edit)


@pytest.mark.parametrize("code", [
    'import importlib\nm = importlib.import_module("private_engine")\n',
    'from importlib import import_module\nm = import_module("private_engine.render")\n',
    'm = __import__("private_engine")\n',
])
def test_the_import_check_refuses_a_literal_dynamic_import(tmp_path, monkeypatch, code):
    chk = _checker()
    apps = tmp_path / "apps"
    for name in ("_suite-server", "good"):
        (apps / name).mkdir(parents=True)
    (apps / "good" / "core.py").write_text('import importlib\nimportlib.import_module("json")\nimportlib.import_module(f"{x}.manifest")\n')
    monkeypatch.setattr(chk, "APPS", apps)
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    assert chk.check_suite("ok", chk._Suite("ok", ("good",))) == []      # stdlib and non-literal names stay allowed
    (apps / "good" / "engine.py").write_text(code)
    assert any("private_engine" in e for e in chk.check_suite("bad", chk._Suite("bad", ("good",))))


def _deploy_tree(tmp_path, monkeypatch):
    """A minimal deploy/apps that passes the check, plus agentic_os/suites.py for the suite image names."""
    chk = _checker()
    (tmp_path / "agentic_os").mkdir()
    (tmp_path / "agentic_os" / "suites.py").write_text((ROOT / "agentic_os" / "suites.py").read_text(encoding="utf-8"))
    deploy = tmp_path / "deploy" / "apps"
    (deploy / "bootstrap").mkdir(parents=True)
    (deploy / "compose.yml").write_text(
        "services:\n  db:\n    image: postgres@sha256:" + "1" * 64 + "\n"
        "  suite-finance:\n    image: ${SUITE_REGISTRY:-ghcr.io/redevops-io}/rails-suite-finance:${SUITE_VERSION:-0.8.6}\n")
    (deploy / "compose.build.yml").write_text("services:\n  suite-finance:\n    build: {context: ../.., dockerfile: Dockerfile.suite}\n")
    (deploy / "Makefile").write_text("up:\n\t./suite.sh up\n")
    (deploy / "suite.sh").write_text('reg="${SUITE_REGISTRY:-ghcr.io/redevops-io}"\n')
    (deploy / ".env.example").write_text("SUITE_REGISTRY=ghcr.io/redevops-io\n")
    (deploy / "bootstrap" / "suites.json").write_text('{"finance": ["lago", "erpnext"]}\n')
    (deploy / "README.md").write_text("Images: ghcr.io/redevops-io/rails-suite-<suite>, source https://github.com/redevops-io/agentic-os.git\n")
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    return chk, deploy


def test_the_deploy_check_passes_on_the_minimal_tree(tmp_path, monkeypatch):
    chk, _ = _deploy_tree(tmp_path, monkeypatch)
    assert chk.check_deploy() == []


@pytest.mark.parametrize("name,text", [
    ("compose.yml", f"  evil:\n    image: ${{X:-{PRIVATE_IMAGE}}}\n"),                                # a private image as a variable default
    ("compose.yml", "  evil:\n    image: ghcr.io/redevops-io/rails-suite-not-a-suite:1\n"),          # a name that only looks like a suite image
    ("compose.yml", "  evil:\n    build: {context: \"git@github.com:redevops-io/private-engine.git\"}\n"),
    ("compose.yml", "  evil:\n    build: {context: \"https://example.invalid/x.git\"}\n"),
    ("compose.yml", "# GHCR.IO/REDEVOPS-IO/PRIVATE-ENGINE\n"),                                          # upper case
    ("Makefile", "login:\n\tdocker login ghcr.io\n"),                                                 # a file without a suffix
    ("Makefile", "login:\n\tPODMAN LOGIN ghcr.io\n"),
    ("bootstrap/suites.json", f'{{"note": "{PRIVATE_IMAGE}"}}\n'),                                      # a .json file
    (".env.example", "SUITE_REGISTRY=ghcr.io/redevops-io/unlisted-x\n"),
    ("suite.sh", "IMG=ghcr.io/redevops-io/${NAME}\n"),                                                 # a name built at run time
    ("suite.sh", 'reg="${SUITE_REGISTRY:-ghcr.io/redevops-io}/private-engine"\n'),
    ("README.md", "git clone git@github.com:redevops-io/private-engine.git\n"),                        # the ssh form
    ("README.md", "curl -O https://raw.githubusercontent.com/redevops-io/private-engine/main/x\n"),
])
def test_the_deploy_check_refuses_every_known_bypass(tmp_path, monkeypatch, name, text):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    f = deploy / name
    f.write_text(f.read_text(encoding="utf-8") + text)
    assert chk.check_deploy()


@pytest.mark.parametrize("bad", [
    "  x:\n    image: ghcr.io/redevops-io/some-other-image:1.0\n",          # a first-party image that is not a public suite image
    "  x:\n    image: example/unpinned:latest\n",                           # a third-party image without a digest
    "  x:\n    image: example/not-listed@sha256:" + "0" * 64 + "\n",        # pinned, but not on the public list
])
def test_the_deploy_check_refuses_an_unlisted_or_unpinned_image(tmp_path, monkeypatch, bad):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    (deploy / "compose.yml").write_text((deploy / "compose.yml").read_text(encoding="utf-8") + bad)
    errs = chk.check_deploy()
    assert errs and all("image" in e for e in errs)


@pytest.mark.parametrize("text", ["run `docker login ghcr.io` first", "see https://github.com/redevops-io/not-a-public-repo"])
def test_the_deploy_check_refuses_a_login_or_an_unlisted_repository(tmp_path, monkeypatch, text):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    (deploy / "README.md").write_text("ok: https://github.com/redevops-io/agentic-os.git\n" + text + "\n")
    assert len(chk.check_deploy()) == 1


def test_the_deploy_check_passes_on_this_tree():
    assert _checker().check_deploy() == []


# ---- follow-ups of the second review: parser directives, blank-line continuations, build requirements, compose structure ----

@pytest.mark.parametrize("directive", [
    "# syntax=docker/dockerfile:1",                     # any frontend image, even the official one by tag
    "#syntax=ghcr.io/redevops-io/private-engine:1",
    "# SYNTAX = docker.io/someone/frontend",
    "# escape=`",
    "# check=skip=all",
])
def test_the_dockerfile_check_refuses_a_parser_directive(tmp_path, monkeypatch, directive):
    errs = _dockerfile_errors(tmp_path, monkeypatch, edit=lambda t: directive + "\n" + t)
    assert any("parser directive" in e for e in errs)


@pytest.mark.parametrize("extra", [
    "RUN true \\\n\n    && curl -fsSL https://example.invalid/x -o /app/x",
    'RUN true \\\n\nLABEL x=1; python3 -c "import urllib.request"',      # Docker joins across the blank line: this is one RUN
    "RUN true \\\n   \n# a comment\n    && wget -q https://example.invalid/x",
])
def test_a_blank_line_inside_a_continuation_is_joined_as_docker_does(tmp_path, monkeypatch, extra):
    assert _dockerfile_errors(tmp_path, monkeypatch, extra=extra)


def _pyproject_errors(tmp_path, monkeypatch, deps, requires):
    chk = _checker()
    (tmp_path / "pyproject.toml").write_text(
        f'[build-system]\nrequires = {requires!r}\nbuild-backend = "hatchling.build"\n[project]\nname = "x"\ndependencies = {deps!r}\n'
        .replace("'", '"'))
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    return chk.check_kernel_dependencies()


PUBLIC_DEP = "runtime-contracts @ git+https://github.com/redevops-io/runtime-contracts.git@v0.3.1"


def test_the_dependency_check_accepts_the_public_repositories(tmp_path, monkeypatch):
    assert _pyproject_errors(tmp_path, monkeypatch, [PUBLIC_DEP, "httpx>=0.27"], ["hatchling>=1.27"]) == []


@pytest.mark.parametrize("deps,requires", [
    ([PUBLIC_DEP], ["hatchling>=1.27", "helper @ git+https://github.com/redevops-io/private-engine.git@v1"]),   # a build requirement
    ([PUBLIC_DEP], ["helper @ https://example.invalid/helper-1.0.tar.gz"]),
    (["x @ git+git://github.com/redevops-io/runtime-contracts.git@v1"], []),                                     # git:// of a public repo
    (["x @ hg+https://example.invalid/repo"], []),
    (["x @ svn+https://example.invalid/repo"], []),
    (["x @ git+ssh://git@github.com/redevops-io/runtime-contracts.git"], []),
    (["x @ file:///tmp/x"], []),
])
def test_the_dependency_check_refuses_any_other_source(tmp_path, monkeypatch, deps, requires):
    assert _pyproject_errors(tmp_path, monkeypatch, deps, requires)


@pytest.mark.parametrize("name,text", [
    ("compose.yml", "include:\n  - ../other/compose.yml\n"),                                             # top-level include
    ("compose.yml", "  evil:\n    extends: {file: ../../other/compose.yml, service: x}\n"),
    ("compose.yml", "  evil:\n    build: {context: ../.., additional_contexts: {src: \"docker-image://example.invalid/x:1\"}}\n"),
    ("compose.yml", "  evil:\n    build: {context: ../.., dockerfile_inline: \"FROM scratch\"}\n"),
    ("compose.yml", "  evil:\n    build: {context: ../.., dockerfile: Dockerfile.other}\n"),
    ("compose.yml", "  evil:\n    build: {context: ../../../..}\n"),                                    # leaves the repository
])
def test_the_deploy_check_refuses_compose_features_that_bring_in_other_inputs(tmp_path, monkeypatch, name, text):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    f = deploy / name
    body = f.read_text(encoding="utf-8")
    f.write_text(text + body if text.startswith("include") else body + text)
    assert chk.check_deploy()


def test_the_deploy_check_accepts_extends_within_deploy_apps(tmp_path, monkeypatch):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    f = deploy / "compose.build.yml"
    f.write_text(f.read_text(encoding="utf-8") + "  other:\n    extends: {file: compose.yml, service: db}\n")
    assert chk.check_deploy() == []


def test_the_deploy_check_refuses_a_symlinked_folder(tmp_path, monkeypatch):
    if not hasattr(os, "symlink"):
        pytest.skip("no symlinks")
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.yml").write_text(f"image: {PRIVATE_IMAGE}\n")
    try:
        (deploy / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted here")
    assert any("symbolic link" in e for e in chk.check_deploy())


# ---- the tag-overwrite refusal fails closed (both publish workflows): run the step's script against a stand-in curl --------
FAKE_CURL = """#!/bin/sh
# token request: print a token unless FAKE_TOKEN_FAIL; manifest request: write a body and print the code for the tag
out=""; url=""
while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2;; -w|-H|--max-time) shift 2;; https://*) url="$1"; shift;; *) shift;; esac; done
cat >/dev/null                                       # the credential arrives on stdin (-K -)
case "$url" in
  *"/token?"*) [ -z "${FAKE_TOKEN_FAIL:-}" ] || exit 22; echo '{"token": "t"}';;
  *"/manifests/"*) tag="${url##*/manifests/}"
    [ -n "$out" ] && echo '{}' > "$out"
    case "$tag" in *-*) code="${FAKE_CODE_LONG:-404}";; *) code="${FAKE_CODE_VERSION:-404}";; esac
    [ "$code" = 000 ] && exit 7
    printf '%s' "$code";;
esac
"""


def _tag_check_script(workflow: str) -> str:
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    job = next(j for j in doc["jobs"].values() if any(s.get("name") == "Refuse to overwrite an existing tag" for s in j.get("steps", [])))
    return next(s for s in job["steps"] if s.get("name") == "Refuse to overwrite an existing tag")["run"]


@pytest.mark.parametrize("workflow", ["oci-release.yml", "oci-suite-release.yml"])
@pytest.mark.parametrize("env,ok", [
    ({}, True),                                                    # both tags answer 404: absent, the push may go ahead
    ({"FAKE_CODE_VERSION": "200"}, False),                        # X.Y.Z exists
    ({"FAKE_CODE_LONG": "200"}, False),                           # X.Y.Z-<commit12> exists
    ({"FAKE_CODE_VERSION": "500"}, False),                        # a server error is not "absent"
    ({"FAKE_CODE_VERSION": "429"}, False),                        # nor a rate limit
    ({"FAKE_CODE_LONG": "401"}, False),
    ({"FAKE_CODE_VERSION": "000"}, False),                        # nor a network error
    ({"FAKE_TOKEN_FAIL": "1"}, False),                            # nor a failed token request
])
def test_the_tag_overwrite_refusal_fails_closed(tmp_path, workflow, env, ok):
    if sys.platform.startswith("win"):
        pytest.skip("bash step")
    import shutil
    import subprocess
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(FAKE_CURL)
    (bin_dir / "curl").chmod(0o755)
    py = shutil.which("python3") or sys.executable
    (bin_dir / "python3").symlink_to(py)
    script = _tag_check_script(workflow)
    assert "secrets." not in script and "imagetools inspect" not in script
    e = {"PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin", "NAME": "rails-suite-finance", "VERSION": "0.8.6", "SHORT": "0123456789ab",
         "REGISTRY_USER": "someone", "REGISTRY_TOKEN": "not-a-real-token", "RUNNER_TEMP": str(tmp_path), **env}
    r = subprocess.run(["bash", "-eo", "pipefail", "-c", script], env=e, capture_output=True, text=True, timeout=60)
    assert (r.returncode == 0) is ok, r.stdout + r.stderr
    assert "not-a-real-token" not in r.stdout + r.stderr
