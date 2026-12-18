"""The public community suite images (Dockerfile.suite, .github/workflows/oci-suite-release.yml, scripts/check_suite_public.py).

One image per domain suite of agentic_os/suites.py, built from this repository and public dependencies only, published by a
workflow that is dispatch-only, gated on a release tag contained in main, scanned, signed, attested and multi-arch. Static
checks: nothing is built, pushed or contacted.
"""
from __future__ import annotations

import importlib.util
import re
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
    chk = _checker()
    good = DOCKERFILE.read_text(encoding="utf-8")
    (tmp_path / "Dockerfile.suite").write_text(good + "\n" + line + "\n")
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    assert chk.check_dockerfile()


@pytest.mark.parametrize("bad", [
    "  x:\n    image: ghcr.io/redevops-io/some-other-image:1.0\n",          # a first-party image that is not a public suite image
    "  x:\n    image: example/unpinned:latest\n",                           # a third-party image without a digest
    "  x:\n    image: example/not-listed@sha256:" + "0" * 64 + "\n",        # pinned, but not on the public list
])
def test_the_deploy_check_refuses_an_unlisted_or_unpinned_image(tmp_path, monkeypatch, bad):
    chk = _checker()
    deploy = tmp_path / "deploy" / "apps"
    deploy.mkdir(parents=True)
    (deploy / "compose.yml").write_text("services:\n  ok:\n    image: postgres@sha256:" + "1" * 64 + "\n" + bad)
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    errs = chk.check_deploy()
    assert errs and all("image" in e or "public suite image" in e for e in errs)


@pytest.mark.parametrize("text", ["run `docker login ghcr.io` first", "see https://github.com/redevops-io/not-a-public-repo"])
def test_the_deploy_check_refuses_a_login_or_an_unlisted_repository(tmp_path, monkeypatch, text):
    chk = _checker()
    deploy = tmp_path / "deploy" / "apps"
    deploy.mkdir(parents=True)
    (deploy / "README.md").write_text("ok: https://github.com/redevops-io/agentic-os.git\n" + text + "\n")
    monkeypatch.setattr(chk, "ROOT", tmp_path)
    assert len(chk.check_deploy()) == 1


def test_the_deploy_check_passes_on_this_tree():
    assert _checker().check_deploy() == []
