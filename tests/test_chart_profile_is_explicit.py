"""Both Helm charts take the security profile from the operator: no default, a clear failure without it, and it reaches the container.

The images refuse to start without ``AGENTIC_OS_PROFILE`` (agentic_os/mission/profile.py), so a chart that does not set it installs
a pod that never starts. The static tests need no helm binary; the rendered ones run ``helm template`` and are skipped without one."""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "deploy" / "reference-system" / "redevops-runtime"
SIDEKICK = ROOT / "deploy" / "sidekick-devops" / "helm"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="no helm binary: set HELM_BIN or put helm (v3/v4) on PATH; the static tests still run")
RUNTIME_NEEDS = ["runtime.image.digest=sha256:" + "a" * 64, "permissions.keySecret=perm-key"]
LEDGER = "/var/lib/redevops/ledger"


def _template(chart, sets):
    cmd = [HELM, "template", "rel", str(chart)]
    for s in sets:
        cmd += ["--set", s]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120,
                          env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("TMPDIR", "/tmp")})


def _docs(chart, sets):
    p = _template(chart, sets)
    assert p.returncode == 0, p.stderr
    return [d for d in yaml.safe_load_all(p.stdout) if d]


def _env(docs, container):
    found = [c for d in docs if d["kind"] == "Deployment" for c in d["spec"]["template"]["spec"]["containers"] if c["name"] == container]
    assert len(found) == 1
    return {e["name"]: e.get("value") for e in found[0]["env"]}


def test_neither_chart_has_a_default_profile():
    assert yaml.safe_load((RUNTIME / "values.yaml").read_text())["runtime"]["profile"] == ""
    assert yaml.safe_load((SIDEKICK / "values.yaml").read_text())["profile"] == ""


# ── the runtime chart ────────────────────────────────────────────────────────────────────────────────────────────────
@needs_helm
@pytest.mark.parametrize("extra", [[], ["runtime.profile="], ["runtime.profile=test"], ["runtime.profile=prod"], ["runtime.profile=null"]],
                         ids=["not set", "empty", "test", "misspelt", "removed"])
def test_the_runtime_chart_does_not_render_without_a_stated_profile(extra):
    p = _template(RUNTIME, RUNTIME_NEEDS + extra)
    assert p.returncode != 0 and "runtime.profile is required and has no default" in p.stderr
    assert "runtime.profile=production" in p.stderr and "runtime.profile=development" in p.stderr


@needs_helm
def test_the_runtime_chart_passes_development_through_and_sets_no_database():
    env = _env(_docs(RUNTIME, RUNTIME_NEEDS + ["runtime.profile=development"]), "runtime")
    assert env["AGENTIC_OS_PROFILE"] == "development"
    assert "AGENTIC_OS_AUTHORITY_DB" not in env and "AGENTIC_OS_REPLAY_DB" not in env


@needs_helm
def test_production_puts_both_databases_on_the_persistent_ledger_volume():
    docs = _docs(RUNTIME, RUNTIME_NEEDS + ["runtime.profile=production"])
    env = _env(docs, "runtime")
    assert env["AGENTIC_OS_PROFILE"] == "production"
    assert (env["AGENTIC_OS_AUTHORITY_DB"], env["AGENTIC_OS_REPLAY_DB"]) == (LEDGER + "/authority.db", LEDGER + "/replay.db")
    spec = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "rel-redevops-runtime")["spec"]["template"]["spec"]
    assert any(m["name"] == "ledger" and m["mountPath"] == LEDGER for m in spec["containers"][0]["volumeMounts"])
    assert next(v for v in spec["volumes"] if v["name"] == "ledger")["persistentVolumeClaim"]


@needs_helm
def test_production_without_a_persistent_ledger_does_not_render():
    p = _template(RUNTIME, RUNTIME_NEEDS + ["runtime.profile=production", "runtime.mission.ledger.persistent=false"])
    assert p.returncode != 0 and "runtime.mission.ledger.persistent=true" in p.stderr


# ── the Sidekick chart ───────────────────────────────────────────────────────────────────────────────────────────────
@needs_helm
@pytest.mark.parametrize("extra", [[], ["profile="], ["profile=test"], ["profile=null"]], ids=["not set", "empty", "test", "removed"])
def test_the_sidekick_chart_does_not_render_without_a_stated_profile(extra):
    p = _template(SIDEKICK, extra)
    assert p.returncode != 0 and "profile is required and has no default" in p.stderr and "--set profile=development" in p.stderr


@needs_helm
def test_the_sidekick_chart_refuses_production_which_its_server_cannot_start_under():
    p = _template(SIDEKICK, ["profile=production"])
    assert p.returncode != 0 and "wires no authority store" in p.stderr


@needs_helm
def test_the_sidekick_chart_passes_development_through():
    assert _env(_docs(SIDEKICK, ["profile=development"]), "sidekick")["AGENTIC_OS_PROFILE"] == "development"


def test_the_sidekick_server_does_not_start_under_production(tmp_path):
    """The premise of the refusal above. When the server wires an authority store this fails: then let the chart accept production."""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": f"{ROOT}{os.pathsep}{SIDEKICK.parent}", "AGENTIC_OS_PACKAGED": "1",
           "AGENTIC_OS_PROFILE": "production", "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
           "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db"), "PYTHONDONTWRITEBYTECODE": "1"}
    env.update({k: v for k, v in os.environ.items() if k == "SYSTEMROOT"})
    p = subprocess.run([sys.executable, "-c", "import sidekick_server"], env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=120)
    assert p.returncode != 0 and "requires a durable authority store" in p.stderr, p.stderr[-800:]
