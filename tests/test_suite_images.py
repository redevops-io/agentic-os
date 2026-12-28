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
    assert errors + chk.check_suites_module() + chk.check_dockerignore() + chk.check_kernel_dependencies() + chk.check_dockerfile() == []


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
    (tmp_path / "agentic_os").mkdir(exist_ok=True)
    (tmp_path / "agentic_os" / "suites.py").write_text((ROOT / "agentic_os" / "suites.py").read_text(encoding="utf-8"))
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
    ([PUBLIC_DEP], ["x @ file:/tmp/x.whl"]),                                                                   # file: with one slash
    (["x @ ./vendor/x"], []),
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
  *"/token?"*) [ -z "${FAKE_TOKEN_FAIL:-}" ] || exit 22; printf '{"token": "%s"}\n' "${FAKE_TOKEN_VALUE-t}";;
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
    ({"FAKE_TOKEN_VALUE": ""}, False),                            # nor an empty token (R-10)
    ({"FAKE_TOKEN_VALUE": "a b"}, False),                         # nor a token a config line could not hold as-is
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


# ---- follow-ups of the review of #1195 (R-1..R-11): every bypass it found has a case here ---------------------------------
FETCH = 'python3 -c "import urllib.request as u; u.urlopen(\'https:\'+\'//example.invalid/x\')"'
#: with `escape=`` ` honoured, Docker joins this RUN and LABEL into one RUN that runs the fetch
HIDDEN_BY_ESCAPE = "RUN true `\nLABEL x=1; " + FETCH


@pytest.mark.parametrize("lead", ["\f", "\v", "\u00a0", "\u2003", "\u0085", "\ufeff"],
                         ids=["form-feed", "vertical-tab", "nbsp", "em-space", "nel", "bom"])
@pytest.mark.parametrize("directive", ["escape=`", "check=skip=all"])
def test_r1_a_directive_behind_exotic_whitespace_is_refused(tmp_path, monkeypatch, lead, directive):
    errs = _dockerfile_errors(tmp_path, monkeypatch, edit=lambda t: f"{lead}# {directive}\n" + t, extra=HIDDEN_BY_ESCAPE)
    assert any("is not allowed; only printable ASCII" in e for e in errs), errs


@pytest.mark.parametrize("sep", ["\r", "\v", "\f", "\x1c", "\u0085", "\u2028", "\u2029"])
def test_r2_a_line_break_python_sees_but_docker_does_not_is_refused(tmp_path, monkeypatch, sep):
    errs = _dockerfile_errors(tmp_path, monkeypatch, extra=f"RUN true{sep}LABEL x=1; {FETCH}")
    assert any("is not allowed; only printable ASCII" in e for e in errs), errs


@pytest.mark.parametrize("extra", ["RUN\tapt-get update", "RUN apt-get update\t&& apt-get autoremove -y", "LABEL x=\"caf\u00e9\""])
def test_r2_tabs_and_non_ascii_anywhere_are_refused(tmp_path, monkeypatch, extra):
    assert any("only printable ASCII" in e for e in _dockerfile_errors(tmp_path, monkeypatch, extra=extra))


@pytest.mark.parametrize("extra", [
    f'LABEL note="<<EOF"\nRUN {FETCH}',                    # Docker reads no heredoc on LABEL: the RUN runs
    f"LABEL note=<<EOF\nRUN {FETCH}",
    f"ENV X=<<EOF\nRUN {FETCH}\nEOF",
    "COPY <<EOF /app/x.py\nimport urllib.request\nEOF",     # a heredoc COPY writes a file the checkout does not hold
    f"RUN cat <<EOF > /app/x.sh\n{FETCH}\nEOF",           # any other heredoc RUN
    f"RUN python - <<PY\nprint(1)\nPY",                   # unquoted: the body would be expanded
    f"RUN python - <<'PY' && {FETCH}\nprint(1)\nPY",
])
def test_r3_a_heredoc_marker_outside_the_one_heredoc_run_is_refused(tmp_path, monkeypatch, extra):
    errs = _dockerfile_errors(tmp_path, monkeypatch, extra=extra)
    assert any("`<<`" in e for e in errs), errs


def test_r3_a_heredoc_ends_only_at_its_exact_marker_line(tmp_path, monkeypatch):
    # an indented " PY" does not end the heredoc for Docker, so the import below it is part of the Python, and is checked
    errs = _dockerfile_errors(tmp_path, monkeypatch, extra="RUN --network=none python - <<'PY'\nprint(1)\n PY\nimport socket\nPY")
    assert errs
    errs = _dockerfile_errors(tmp_path, monkeypatch, extra="RUN --network=none python - <<'PY'\nprint(1)")
    assert any("no end line" in e for e in errs), errs


@pytest.mark.parametrize("extra", [
    # the review's two denylist bypasses: built-up names, and a word split across a continuation (Docker inserts nothing)
    "RUN python3 -c \"import importlib as i; m=i.import_module('url'+'lib.request'); getattr(m,'url'+'open')('https:'+'//example.invalid/x')\"",
    "RUN python3 -c \"import urll\\\nib.request as u; getattr(u,'url'+'open')('https:'+'//example.invalid/x')\"",
    "RUN apt-get update && sh -c 'true'",
    "RUN apt-get update; apt-get autoremove -y",
    "RUN apt-get update | true",
    "RUN apt-get update || true",
    "RUN apt-get update && $(printf true)",
    "RUN apt-get update && `true`",
    "RUN apt-get install -y --no-install-recommends git openssh-client",
    "RUN rm -rf /app",
    "RUN mkdir -p /data && chown app:app /data > /etc/pip.conf",
    "RUN --mount=type=cache,target=/root/.cache true",
    "RUN apt-get update &&",
    "RUN pip3.12 install --no-cache-dir uvicorn",
    "RUN python -m pip install --no-cache-dir uvicorn",
    "RUN pip install --no-cache-dir uvicorn[standard]",               # unquoted: a shell glob
])
def test_r4_a_run_outside_the_allowlist_is_refused(tmp_path, monkeypatch, extra):
    assert _dockerfile_errors(tmp_path, monkeypatch, extra=extra)


@pytest.mark.parametrize("code", [
    "import importlib\nimportlib.import_module('socket')",
    "import os\nos.system('true')",
    "import os\nos.popen('true')",
    "import os\nos.execv('/bin/true', ['true'])",
    "import socket",
    "from urllib import request",
    "__import__('socket')",
    "import sys\nsys.modules['os'].system('true')",
    "x = getattr(__builtins__, 'ev' + 'al')",
    "exec('print(1)')",
    "print('see https://example.invalid/x')",
    "from . import x",
])
def test_r4_the_heredoc_python_is_held_to_its_allowlist(tmp_path, monkeypatch, code):
    errs = _dockerfile_errors(tmp_path, monkeypatch, extra=f"RUN --network=none python - <<'PY'\n{code}\nPY")
    assert errs


@pytest.mark.parametrize("extra", [
    "ENV PIP_SCHEME=https:\nENV PIP_INDEX_URL=${PIP_SCHEME}//pypi.example.invalid/simple",   # built from split pieces
    "ENV PIP_CONFIG_FILE=/app/deploy/assets/pip.conf",
    "ENV PIP_EXTRA_INDEX_URL=https://pypi.example.invalid/simple",
    "ENV UV_INDEX_URL=https://pypi.example.invalid/simple",
    "ENV uv_index=x",
    "ARG PIP_INDEX_URL",
    "ARG UV_EXTRA_INDEX_URL=https://pypi.example.invalid/simple",
    "ENV PIP_INDEX_URL https://pypi.example.invalid/simple",                                   # the legacy form
    "RUN PIP_EXTRA_INDEX_URL=$X pip install --no-cache-dir .",
    "RUN PIP_INDEX_URL=x pip install --no-cache-dir .",
    "ENV HTTPS_PROXY=http://192.0.2.1:3128",
    "ENV A=pi\nENV ${A}P_INDEX_URL=x",
    "ENV SUITE=${OTHER}",
    "ARG SUITE=${X}",
])
def test_r5_env_and_arg_cannot_choose_where_pip_installs_from(tmp_path, monkeypatch, extra):
    assert _dockerfile_errors(tmp_path, monkeypatch, extra=extra)


@pytest.mark.parametrize("text", [
    "  evil:\n    build: {context: ../../apps/support}\n",                                     # that folder's own Dockerfile
    "  evil:\n    build: ../../apps/support\n",                                                # the string form
    "  evil:\n    build: ../..\n",
    "  evil:\n    build: {context: ../../apps/support, dockerfile: Dockerfile.suite}\n",       # the right name, another context
    "  evil:\n    build: {context: ../.., dockerfile: Dockerfile.suite, cache_from: [\"type=registry,ref=registry.example.invalid/c\"]}\n",
    "  evil:\n    build: {context: ../.., dockerfile: Dockerfile.suite, cache_to: [\"type=registry,ref=registry.example.invalid/c\"]}\n",
    "  evil:\n    build: {context: ../.., dockerfile: Dockerfile.suite, args: {HTTPS_PROXY: \"http://192.0.2.1:3128\"}}\n",
    "  evil:\n    build: {context: ../.., dockerfile: Dockerfile.suite, args: [\"PIP_INDEX_URL=x\"]}\n",
    "  evil:\n    build: {context: ../.., dockerfile: Dockerfile.suite, args: {SUITE: not-a-suite}}\n",
    "  evil:\n    build: {context: ../.., dockerfile: Dockerfile.suite, network: host}\n",
    "  evil:\n    build: {context: ../.., dockerfile: Dockerfile.suite, target: kernel}\n",
    "  evil:\n    build: {context: ../..}\n",                                                   # no dockerfile: ../../Dockerfile
])
def test_r6_a_compose_build_is_exactly_dockerfile_suite_from_the_root(tmp_path, monkeypatch, text):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    f = deploy / "compose.build.yml"
    f.write_text(f.read_text(encoding="utf-8") + text)
    assert chk.check_deploy()


@pytest.mark.parametrize("args", ["{SUITE: finance}", "[\"SUITE=finance\"]"])
def test_r6_the_suite_argument_is_accepted(tmp_path, monkeypatch, args):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    f = deploy / "compose.build.yml"
    f.write_text(f.read_text(encoding="utf-8").replace("dockerfile: Dockerfile.suite}", f"dockerfile: Dockerfile.suite, args: {args}}}"))
    assert "args" in f.read_text(encoding="utf-8")
    assert chk.check_deploy() == []


def test_r7_ci_runs_the_deploy_check_on_every_pull_request():
    wf = ROOT / ".github" / "workflows" / "suite-public-check.yml"
    doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
    on = doc.get("on", doc.get(True))
    assert "pull_request" in on and on["pull_request"] in (None, {})               # every pull request, any base
    assert doc["permissions"] == {"contents": "read"} and "secrets." not in wf.read_text(encoding="utf-8")
    runs = [s.get("run", "") for j in doc["jobs"].values() for s in j["steps"]]
    assert "python scripts/check_suite_public.py --deploy" in runs
    assert any(re.fullmatch(r"python -m pip install --no-cache-dir pyyaml==[0-9.]+", r) for r in runs)
    for j in doc["jobs"].values():
        for s in j["steps"]:
            assert "uses" not in s or re.search(r"@[0-9a-f]{40}$", s["uses"]), s["uses"]


@pytest.mark.parametrize("extra", ["RUN", "ENV", "LABEL", "RUN   "])
def test_r8_an_instruction_without_arguments_is_a_finding_not_a_crash(tmp_path, monkeypatch, extra):
    errs = _dockerfile_errors(tmp_path, monkeypatch, extra=extra)
    assert any("without arguments" in e for e in errs), errs


@pytest.mark.parametrize("workflow", ["oci-release.yml", "oci-suite-release.yml"])
def test_r9_r10_r11_the_tag_check_step(workflow):
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    step = next(s for j in doc["jobs"].values() for s in j.get("steps", []) if s.get("name") == "Refuse to overwrite an existing tag")
    assert step.get("shell") == "bash"                       # bash -eo pipefail on Actions, as the test above runs it
    assert "application/vnd.oci.artifact.manifest.v1+json" in step["run"]
    assert 'echo "::add-mask::${tok}"' in step["run"] and '""|*[!A-Za-z0-9._~+/=-]*)' in step["run"]


def _egress_tree(tmp_path, monkeypatch, dockerfile=None):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    egress = tmp_path / "deploy" / "egress"
    egress.mkdir()
    for name in ("proxy.py", "forward.py"):
        (egress / name).write_text("# stand-in\n")
    (egress / "Dockerfile").write_text(dockerfile if dockerfile is not None else (ROOT / "deploy" / "egress" / "Dockerfile").read_text(encoding="utf-8"))
    (deploy / "compose.egress.yml").write_text("services:\n  egress:\n    build: ../egress\n  forward-x:\n    build: {context: ../egress}\n")
    return chk


def test_r6_the_egress_overlay_build_is_the_one_other_build_and_its_dockerfile_passes(tmp_path, monkeypatch):
    assert _egress_tree(tmp_path, monkeypatch).check_deploy() == []


@pytest.mark.parametrize("edit", [
    lambda t: t.replace("FROM python:3.13-slim", "FROM registry.example.invalid/python:3.13-slim"),
    lambda t: t.replace("RUN useradd", "RUN curl -fsSL https://example.invalid/x -o /x && useradd"),
    lambda t: t.replace("RUN useradd", "RUN apt-get update && useradd"),
    lambda t: t + "ADD https://example.invalid/x /x\n",
    lambda t: t + "COPY --from=registry.example.invalid/x:1 /x /x\n",
    lambda t: t + "COPY ../apps/support/core.py /x\n",
    lambda t: t.replace("FROM python:3.13-slim", "FROM python:3.13-slim\rRUN true"),
    lambda t: "# syntax=docker/dockerfile:1\n" + t,
    lambda t: t + "FROM python:3.13-slim\n",
], ids=["other-registry", "curl", "other-command", "add", "copy-from", "copy-outside", "cr", "directive", "two-froms"])
def test_r6_the_egress_dockerfile_is_held_to_its_allowlist(tmp_path, monkeypatch, edit):
    text = (ROOT / "deploy" / "egress" / "Dockerfile").read_text(encoding="utf-8")
    assert edit(text) != text
    assert _egress_tree(tmp_path, monkeypatch, edit(text)).check_deploy()


@pytest.mark.parametrize("build", ["../egress/..", "{context: ../egress, dockerfile: Dockerfile}", "{context: ../egress, args: {SUITE: finance}}",
                                   "../../deploy/egress/../../apps/support"])
def test_r6_the_egress_build_takes_no_dockerfile_key_and_no_argument(tmp_path, monkeypatch, build):
    chk = _egress_tree(tmp_path, monkeypatch)
    (tmp_path / "deploy" / "apps" / "compose.egress.yml").write_text(f"services:\n  egress:\n    build: {build}\n")
    assert chk.check_deploy()


@pytest.mark.parametrize("rel", ["compose.extra.YML", "metabase-theme/compose.yml", "sub/dir/x.yaml"])
def test_every_yaml_file_under_deploy_apps_is_read_as_compose(tmp_path, monkeypatch, rel):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    p = deploy / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("services:\n  x:\n    image: registry.example.invalid/x:1\n")
    assert any("registry.example.invalid/x:1" in e for e in chk.check_deploy())



# ---- follow-ups of the review of #1196 (S-1..S-4, S-8, S-9) ---------------------------------------------------------------
def _in_heredoc(code: str):
    """An edit that adds `code` at the end of the real heredoc body (before its marker line)."""
    return lambda t: t.replace("\nPY\n", "\n" + code + "\nPY\n", 1)


def test_s1_the_heredoc_body_is_pinned_by_its_sha256():
    import hashlib
    chk = _checker()
    bodies = [b for _, _, b in chk._instructions(chk._raw_text(DOCKERFILE))[0] if b is not None]
    assert len(bodies) == 1 and hashlib.sha256(bodies[0].encode()).hexdigest() in chk.HEREDOC_SHA256


@pytest.mark.parametrize("code", [
    "from os import system as s\ns('true')",                                               # (a) a from-import
    "from os import popen",
    "from sys import modules",
    "import agentic_os.suites\nagentic_os.fleet.subprocess.getoutput('true')",              # (b) a shell through a kernel package
    "Path('/app/agentic_os/suites.py').write_text('print(1)')\nimport agentic_os.suites",   # (c) write, then import
    "Path('tarfile.py').write_text('print(1)')\nshutil.make_archive('/tmp/x', 'gztar', '/out')",   # (d) a lazy import from cwd
    "Path('/out/apps/_suite-server/serve.py').write_text('print(1)')",                       # (e) rewrite what the image ships
    "",                                                                                       # a blank line is a different body too
    "# a comment",
])
def test_s1_any_other_heredoc_body_is_refused(tmp_path, monkeypatch, code):
    errs = _dockerfile_errors(tmp_path, monkeypatch, edit=_in_heredoc(code))
    assert any("HEREDOC_SHA256" in e for e in errs), errs


def test_s8_a_coding_cookie_changes_the_body_and_is_refused(tmp_path, monkeypatch):
    errs = _dockerfile_errors(tmp_path, monkeypatch, edit=lambda t: t.replace("RUN --network=none python - <<'PY'\n", "RUN --network=none python - <<'PY'\n# coding: utf-7\n", 1))
    assert any("HEREDOC_SHA256" in e for e in errs), errs


@pytest.mark.parametrize("edit", [
    lambda t: t.replace("WORKDIR /app\n", "WORKDIR /app\nENV HOME=/app/deploy/assets\n", 1),                 # pip reads $HOME/.config/pip
    lambda t: t.replace("WORKDIR /app\n", "WORKDIR /app\nENV HOME=/home/app\n", 1),                         # even the right value, before pip
    lambda t: t.replace("HOME=/home/app", "HOME=/app/deploy/assets"),
    lambda t: t.replace("PYTHONPATH=/app/apps", "PYTHONPATH=/app/deploy/assets"),                            # sitecustomize.py from there
    lambda t: t.replace("PORT=8300", "PORT=8300 XDG_CONFIG_HOME=/app/deploy/assets"),
    lambda t: t.replace("COPY deploy/assets ./deploy/assets", "COPY deploy/assets/pip.conf /etc/pip.conf"),
    lambda t: t.replace("COPY deploy/assets ./deploy/assets", "COPY deploy/assets /usr/local/lib/python3.12/site-packages/"),
    lambda t: t.replace("COPY deploy/assets ./deploy/assets", "COPY deploy/assets /root/.config/pip"),
    lambda t: t.replace("LICENSING.md ./", "LICENSING.md sitecustomize.py ./"),
    lambda t: t.replace("COPY agentic_os ./agentic_os", "COPY --chown=0:0 agentic_os ./agentic_os"),
    lambda t: t.replace("WORKDIR /app", "WORKDIR /usr/local/lib/python3.12/site-packages", 1),
    lambda t: t.replace("COPY --from=select /out/apps /app/apps", "COPY --from=kernel /out/apps /app/apps"),
], ids=["home-before-pip", "home-right-value-before-pip", "home-other", "pythonpath", "xdg", "copy-etc-pip-conf", "copy-site-packages",
        "copy-config-pip", "copy-sitecustomize", "copy-chown", "workdir"] + ["copy-from-other-stage"])
def test_s2_pip_and_python_cannot_be_configured_by_env_copy_or_workdir(tmp_path, monkeypatch, edit):
    assert _dockerfile_errors(tmp_path, monkeypatch, edit=edit)


@pytest.mark.parametrize("base", ["python:3.13-slim", "python:3.12-slim", "python:3.13-slim@sha256:" + "0" * 63])
def test_s3_the_egress_base_must_be_pinned_by_digest(tmp_path, monkeypatch, base):
    text = (ROOT / "deploy" / "egress" / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM python:3\.13-slim@sha256:[0-9a-f]{64}$", text, re.M), "the egress base is pinned"
    changed = re.sub(r"^FROM \S+$", f"FROM {base}", text, count=1, flags=re.M)
    assert changed != text
    assert any("pinned by its digest" in e for e in _egress_tree(tmp_path, monkeypatch, changed).check_deploy())


@pytest.mark.parametrize("name,text", [
    ("compose.yml", "models:\n  m: {model: registry.example.invalid/private/model:1}\n"),               # Docker Model Runner pulls it
    ("compose.yml", "  evil:\n    provider: {type: example-plugin}\n"),                                  # a provider plugin runs on the host
    ("compose.yml", "  evil:\n    image: postgres@sha256:" + "1" * 64 + "\n    models: [m]\n"),
    ("compose.yml", "configs:\n  c: {file: ../../../../etc/x}\n"),
    ("compose.yml", "secrets:\n  s: {file: ../../../outside}\n"),
    ("compose.yml", "unknown-top: {}\n"),
    ("compose.yml", "  evil:\n    image: postgres@sha256:" + "1" * 64 + "\n    develop: {watch: []}\n"),
    ("other.yaml", "models:\n  m: {model: registry.example.invalid/x:1}\n"),                            # any YAML can be passed with -f
])
def test_s4_compose_keys_outside_the_allowlist_are_refused(tmp_path, monkeypatch, name, text):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    f = deploy / name
    body = f.read_text(encoding="utf-8") if f.exists() else ""
    f.write_text(body + text if text.startswith("  ") else text + body)
    assert chk.check_deploy()


def test_s9_only_the_state_folder_at_the_top_of_deploy_apps_is_skipped(tmp_path, monkeypatch):
    chk, deploy = _deploy_tree(tmp_path, monkeypatch)
    hidden = deploy / "x" / ".suite"
    hidden.mkdir(parents=True)
    (hidden / "compose.yml").write_text("services:\n  x:\n    image: registry.example.invalid/x:1\n")
    assert any("registry.example.invalid/x:1" in e for e in chk.check_deploy())
    state = deploy / ".suite" / "proj"
    state.mkdir(parents=True)
    (state / "notes.yml").write_text("services:\n  x:\n    image: registry.example.invalid/y:1\n")
    assert not any("registry.example.invalid/y:1" in e for e in chk.check_deploy())


# ---- follow-ups of the delta review of #1196 (N-1..N-5): video-ad never reaches a suite image -------------------------------
def _suites_errors(tmp_path, monkeypatch, edit):
    chk = _checker()
    (tmp_path / "agentic_os").mkdir(exist_ok=True)
    text = (ROOT / "agentic_os" / "suites.py").read_text(encoding="utf-8")
    changed = edit(text)
    assert changed != text
    (tmp_path / "agentic_os" / "suites.py").write_text(changed)
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    return chk.check_suites_module()


def test_n2_suites_py_as_written_is_accepted():
    assert _checker().check_suites_module() == []


def test_n2_the_static_suites_match_what_the_build_imports():
    """What the checker reads is what `from agentic_os.suites import DOMAIN_SUITES` gives the build."""
    suites = _checker()._suites()
    assert [s.name for s in DOMAIN_SUITES] == list(suites)
    for s in DOMAIN_SUITES:
        assert tuple(s.apps) == suites[s.name].apps and not set(s.apps) & _checker().EXCLUDED_APPS


@pytest.mark.parametrize("tail", [
    "import dataclasses\nREVENUE = dataclasses.replace(REVENUE, apps=REVENUE.apps + ('video-ad',))\n",   # the review's proof
    "DOMAIN_SUITES = (REVENUE,) + DOMAIN_SUITES[1:]\n",
    "REVENUE.apps += ('video-ad',)\n",
    "object.__setattr__(REVENUE, 'apps', REVENUE.apps + ('video-ad',))\n",
    "for _s in DOMAIN_SUITES:\n    pass\n",
    "if True:\n    DOMAIN_SUITES = ()\n",
    "def f():\n    global DOMAIN_SUITES\n    DOMAIN_SUITES = ()\n",
    "def f(x=print('import time')):\n    return x\n",
    "@print\ndef f():\n    return 1\n",
    "from agentic_os import fleet\n",
    "EXTRA = Suite(name='extra', apps=tuple(['video-ad']))\n",
    "EXTRA = Suite('extra', apps=('billing',))\n",
])
def test_n2_suites_py_cannot_change_a_suite_at_import_time(tmp_path, monkeypatch, tail):
    assert _suites_errors(tmp_path, monkeypatch, lambda t: t + "\n" + tail)


def test_n2_a_literal_suite_with_an_excluded_app_is_refused():
    chk = _checker()
    assert any("excluded" in e for e in chk.check_suite("revenue", chk._Suite("revenue", ("agentic-crm", "video-ad"))))


def test_n2_the_suite_dockerignore_keeps_excluded_apps_out_of_the_build_context(tmp_path, monkeypatch):
    chk = _checker()
    assert chk.check_dockerignore() == []
    for name in (".dockerignore", "Dockerfile.suite.dockerignore"):
        (tmp_path / name).write_text((ROOT / name).read_text(encoding="utf-8"))
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    assert chk.check_dockerignore() == []
    p = tmp_path / "Dockerfile.suite.dockerignore"
    good = p.read_text(encoding="utf-8")
    for bad in (good.replace("apps/video-ad\n", ""), good + "!apps/video-ad\n", good.replace("**/.env\n", "", 1),
                good.replace("agentic_os/app_kit/capability_manifests/video-ad.json\n", "")):
        p.write_text(bad)
        assert chk.check_dockerignore(), bad[-120:]
    p.unlink()
    assert chk.check_dockerignore()
    p.symlink_to(tmp_path / ".dockerignore")
    assert chk.check_dockerignore()


@pytest.mark.parametrize("extra", [
    "COPY apps /src/apps",                                   # the final stage: every app of every suite
    "COPY apps /app/apps",
    "COPY apps/video-ad /app/apps/video-ad",
    "COPY --from=select /src/apps /app/apps",                # the select stage's full copy, not its selection
    "FROM kernel AS extra\nCOPY apps /src/apps",             # a stage after the image: the image must be the last, unnamed stage
], ids=["final-src-apps", "final-app-apps", "final-video-ad", "from-select-src", "named-last-stage"])
def test_n2_only_the_select_stage_takes_apps_and_the_image_only_its_selection(tmp_path, monkeypatch, extra):
    assert _dockerfile_errors(tmp_path, monkeypatch, extra=extra)


@pytest.mark.parametrize("base", ["select", "python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"],
                         ids=["final-from-select", "final-from-base"])
def test_n2_the_image_is_built_on_the_kernel_stage_only(tmp_path, monkeypatch, base):
    """A final `FROM select` would carry the select stage's /src/apps (every suite's apps) under a path the image gate
    does not list as /app/apps; the last stage's base is exactly `kernel`."""
    assert "\nFROM kernel\n" in (Path(__file__).resolve().parents[1] / "Dockerfile.suite").read_text(encoding="utf-8")
    assert _dockerfile_errors(tmp_path, monkeypatch, edit=lambda t: t.replace("\nFROM kernel\n", f"\nFROM {base}\n", 1))


def test_n2_the_select_stage_copy_is_refused_in_the_kernel_stage(tmp_path, monkeypatch):
    assert _dockerfile_errors(tmp_path, monkeypatch, edit=lambda t: t.replace("COPY deploy/assets ./deploy/assets\n",
                                                                               "COPY deploy/assets ./deploy/assets\nCOPY apps /src/apps\n", 1))


@pytest.mark.parametrize("edit", [
    lambda t: t.replace("RUN --network=none python - <<'PY'", "RUN python - <<'PY'"),        # the heredoc imports the kernel: offline
    lambda t: t.replace("RUN --network=none groupadd", "RUN groupadd"),
    lambda t: t.replace("RUN --network=none groupadd", "RUN --network=host groupadd"),
    lambda t: t.replace("RUN apt-get update", "RUN --network=none apt-get update"),           # the install RUN takes no flag
], ids=["heredoc-online", "user-online", "user-host", "install-flag"])
def test_n1_every_run_but_the_install_run_is_offline(tmp_path, monkeypatch, edit):
    assert _dockerfile_errors(tmp_path, monkeypatch, edit=edit)


def _apps_tree(tmp_path, monkeypatch):
    chk = _checker()
    apps = tmp_path / "apps"
    for name in ("_suite-server", "good"):
        (apps / name).mkdir(parents=True)
        (apps / name / "core.py").write_text("import json\n")
    monkeypatch.setattr(chk, "APPS", apps)
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    assert chk.check_suite("s", chk._Suite("s", ("good",))) == []
    return chk, apps


def test_n3_a_symbolic_link_inside_a_suite_app_is_refused(tmp_path, monkeypatch):
    chk, apps = _apps_tree(tmp_path, monkeypatch)
    hidden = tmp_path / "zz-unscanned"
    hidden.mkdir()
    (hidden / "x.py").write_text("import private_engine\n")
    try:
        (apps / "good" / "vendor").symlink_to(hidden, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted here")
    assert any("symbolic link" in e for e in chk.check_suite("s", chk._Suite("s", ("good",))))
    (apps / "good" / "vendor").unlink()
    (apps / "good" / "x.py").symlink_to(hidden / "x.py")
    assert any("symbolic link" in e for e in chk.check_suite("s", chk._Suite("s", ("good",))))


@pytest.mark.parametrize("name", ["engine.cpython-312-x86_64-linux-gnu.so", "engine.pyd", "lib/engine.dylib"])
def test_n5_a_compiled_module_inside_a_suite_app_is_refused(tmp_path, monkeypatch, name):
    chk, apps = _apps_tree(tmp_path, monkeypatch)
    p = apps / "good" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x7fELF")
    assert any("compiled module" in e for e in chk.check_suite("s", chk._Suite("s", ("good",))))


def test_n4_the_egress_base_is_pinned_to_the_reviewed_digest():
    text = (ROOT / "deploy" / "egress" / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM python:3\.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7$", text, re.M)
