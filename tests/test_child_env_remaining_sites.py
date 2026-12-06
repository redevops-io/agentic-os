"""The remaining launches that need no secret get the allowlisted environment (agentic_os._platform.child_env), and the
guard now covers every module of ``agentic_os``: a launch passes ``env=child_environment(...)`` (or an empty
environment), or it is one of the named exceptions below, each with the reason it keeps another environment.

Synthetic canary secrets are planted in the parent; each launch's environment is handed to a real child that reports
what it received. Finite canary tests: they show these launches pass none of these variables on, not that no secret can
ever reach a child (an allowlist is not isolation)."""
from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_child_env import CANARY_NAMES, DUMP, ROUTE_NAMES, _assert_no_canary, _child_sees, launch_violations

ROOT = Path(__file__).resolve().parents[1]
_REAL_RUN = subprocess.run

#: Launches that keep an environment other than the allowlist, with the reason. The number is how many launches in that
#: module the guard accepts unconverted; a new one fails the guard until it is converted or listed here with its reason.
EXCEPTIONS = {
    "agentic_os/fleet.py": (1, "docker compose interpolates the module's compose file from the environment; the module's "
                               "own settings come from there"),
    "agentic_os/mission/installer.py": (1, "the docker CLI, or ssh to a remote docker host, needs the user's docker context "
                                           "and ssh agent (credential routes); remote operations are a separate change"),
    "agentic_os/mission/membrane.py": (1, "the contained runner builds its own environment from the sandbox's named "
                                          "passthrough (nothing by default)"),
    "agentic_os/knowledge/isolated.py": (1, "the extraction worker builds its own minimal environment (child_env())"),
}


@pytest.fixture
def canaries(monkeypatch):
    import secrets
    planted = {}
    for name in CANARY_NAMES + ROUTE_NAMES:
        value = "canary-" + secrets.token_hex(16)
        monkeypatch.setenv(name, value)
        planted[name] = value
    return planted


def _capture(monkeypatch, module, result=None):
    """Replace ``module.subprocess.run`` and return the dict its launches' keyword arguments land in."""
    seen = {}

    def fake(argv, **kw):
        seen.update(kw)
        seen["argv"] = list(argv)
        return result if result is not None else subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(module.subprocess, "run", fake)
    return seen


# ── the guard over all of agentic_os ───────────────────────────────────────────────────────────────────

def _modules():
    return sorted(p for p in (ROOT / "agentic_os").rglob("*.py") if "__pycache__" not in p.parts)


@pytest.mark.parametrize("path", _modules(), ids=lambda p: str(p.relative_to(ROOT)))
def test_every_launch_in_agentic_os_uses_the_allowlist_or_is_a_named_exception(path):
    rel = str(path.relative_to(ROOT)).replace(os.sep, "/")
    violations = launch_violations(path.read_text(encoding="utf-8"))
    allowed = EXCEPTIONS.get(rel, (0, ""))[0]
    assert len(violations) <= allowed, (rel, violations)


def test_every_exception_is_still_needed():
    for rel, (allowed, reason) in EXCEPTIONS.items():
        assert reason
        assert len(launch_violations((ROOT / rel).read_text(encoding="utf-8"))) == allowed, rel


# ── the converted launches ─────────────────────────────────────────────────────────────────────────────

def test_fleet_git_clone(canaries, tmp_path, monkeypatch):
    from agentic_os import fleet as F
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    seen = _capture(monkeypatch, F)
    monkeypatch.setattr(F.shutil, "which", lambda n: "/usr/bin/" + n)
    fl = F.Fleet.__new__(F.Fleet)
    fl.workdir = tmp_path
    fl._ensure_checkout(type("M", (), {"path": "", "name": "m", "url": "https://example.invalid/m.git"})())
    assert seen["argv"][:2] == ["git", "clone"]
    env = seen["env"]
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["HTTPS_PROXY"] == "http://proxy.invalid:3128" and env.get("HOME")
    _assert_no_canary(_child_sees(env), canaries)


def test_pair_runner(canaries):
    from agentic_os.mission import pair_real
    rc, out, _ = pair_real._subprocess_run([sys.executable, "-c", DUMP])
    assert rc == 0
    _assert_no_canary(json.loads(out), canaries)


def test_device_posture_probes(canaries, monkeypatch):
    from agentic_os.mission import device_posture as D
    seen = _capture(monkeypatch, D)
    monkeypatch.setattr(D.shutil, "which", lambda n: "/usr/bin/" + n)
    D._probe_tailscale()
    _assert_no_canary(_child_sees(seen["env"]), canaries)
    seen.clear()
    D._probe_gpu()
    _assert_no_canary(_child_sees(seen["env"]), canaries)


def test_runtime_meta_git_probe(canaries, monkeypatch):
    from agentic_os.mission import runtime_meta as R
    for k in ("REDEVOPS_SOURCE_COMMIT", "SOURCE_COMMIT", "GIT_COMMIT", "GIT_SHA"):
        monkeypatch.delenv(k, raising=False)
    seen = {}

    def fake(argv, **kw):
        seen.update(kw)
        return "abc123\n"
    monkeypatch.setattr(R.subprocess, "check_output", fake)
    assert R._source_commit() == "abc123"
    _assert_no_canary(_child_sees(seen["env"]), canaries)


def test_bootstrap_windows_runner_gets_only_the_named_values(canaries, tmp_path):
    from agentic_os.secrets import bootstrap
    out = tmp_path / "env.json"
    code = f"import json, os; open({str(out)!r}, 'w').write(json.dumps(dict(os.environ)))"
    assert bootstrap._default_runner([sys.executable, "-c", code], {"RDV_N": "SOME_NAME"}) == 0
    seen = json.loads(out.read_text())
    assert seen["RDV_N"] == "SOME_NAME"
    _assert_no_canary(seen, canaries)


def test_child_memory_ps_probe(canaries, monkeypatch):
    from agentic_os.knowledge import child_memory as C
    seen = _capture(monkeypatch, C, subprocess.CompletedProcess([], 0, "12\n", ""))
    C.posix_group_rss(1)
    _assert_no_canary(_child_sees(seen["env"]), canaries)


def test_compensation_runner_boot_id_probe(canaries, monkeypatch):
    from agentic_os.mission import compensation_runner as CR
    seen = {}

    def fake(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, "boot", "")
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(CR, "_BOOT", None)
    real_open = open

    def no_proc(path, *a, **k):
        if str(path).startswith("/proc/"):
            raise OSError("no /proc")
        return real_open(path, *a, **k)
    monkeypatch.setattr("builtins.open", no_proc)
    CR._boot_id()
    monkeypatch.setattr("builtins.open", real_open)
    if seen:                                               # the sysctl fallback ran (not every platform takes it)
        _assert_no_canary(_child_sees(seen["env"]), canaries)


def test_edge_sentinel_docker_cli_gets_the_daemon_names_only(canaries, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "apps"))
    core = importlib.import_module("edge-sentinel.core")
    monkeypatch.setenv("DOCKER_CONTEXT", "remote-ctx")
    seen = _capture(monkeypatch, core)
    core._cscli(["version"])
    env = seen["env"]
    assert env["DOCKER_CONTEXT"] == "remote-ctx"
    assert env["DOCKER_HOST"] == canaries["DOCKER_HOST"]   # named: the docker CLI needs it to reach the daemon
    seen_child = _child_sees(env)
    # DOCKER_HOST is not ssh://, so no agent socket; nothing else of the planted set
    _assert_no_canary(seen_child, {k: v for k, v in canaries.items() if k not in ("DOCKER_HOST", "DOCKER_CONFIG")})


def test_social_autopilot_psql_gets_its_password_and_nothing_else(canaries, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "apps"))
    core = importlib.import_module("social-autopilot.core")
    monkeypatch.setattr(core, "PG_PASSWORD", "pg-test-password-" + "x" * 8)
    monkeypatch.setattr(core, "credentials_error", lambda: None)
    seen = _capture(monkeypatch, core)
    core._psql("select 1")
    env = seen["env"]
    assert env["PGPASSWORD"] == "pg-test-password-xxxxxxxx"
    _assert_no_canary(_child_sees(env), canaries)


def test_deploy_scan_nmap_gets_the_short_allowlist(canaries, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "apps"))
    scan = importlib.import_module("deploy-scan.scanners.nmap_web")
    monkeypatch.setattr(scan.shutil, "which", lambda n: "/usr/bin/nmap")
    seen = _capture(monkeypatch, scan, subprocess.CompletedProcess([], 0, "<nmaprun/>", ""))
    scan.run("127.0.0.1")
    _assert_no_canary(_child_sees(seen["env"]), canaries)


def test_deploy_scan_launches_all_name_their_environment():
    for rel in ("apps/deploy-scan/scanners/nmap_web.py",):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "env=tool_environment()" in src, rel


# ── review of #1048 (adversarial cases, pinned) ────────────────────────────────────────────────────────

@pytest.mark.parametrize("src", [
    "import subprocess, os\nsubprocess.run(['x'], env=child_environment(extra=dict(os.environ)))",
    "import subprocess, os\nsubprocess.run(['x'], env=child_environment(extra={**os.environ}))",
    "import subprocess, os\nenv = child_environment()\nenv.update(os.environ)\nsubprocess.run(['x'], env=env)",
    "import subprocess, os\nenv = child_environment()\nenv |= os.environ\nsubprocess.run(['x'], env=env)",
    "import subprocess, os\ndef f():\n    env = child_environment()\n    env = dict(os.environ)\n    subprocess.run(['x'], env=env)",
    "import subprocess, os\ndef f():\n    for env in (os.environ,):\n        subprocess.run(['x'], env=env)",
    "import multiprocessing\nmultiprocessing.Process(target=print).start()",
    "from multiprocessing import Pool\nPool(2)",
    "import pty\npty.spawn(['x'])",
])
def test_guard_rejects_inheriting_forms(src):
    assert launch_violations(src) != [], src


def test_guard_is_scoped_per_function():
    """B-1: an unrelated `env = dict(os.environ)` in another function must not condemn a converted launch."""
    src = ("import subprocess, os\n"
           "def clone():\n    env = child_environment()\n    subprocess.run(['git'], env=env)\n"
           "def compose():\n    env = dict(os.environ)\n    subprocess.run(['docker'], env=env)\n")
    assert len(launch_violations(src)) == 1


@pytest.mark.parametrize("src", [
    "import subprocess, os\nsubprocess.run(['x'], env=child_environment(extra={n: os.environ[n] for n in ('A',) if os.environ.get(n)}))",
    "import subprocess, threading\ndef f(lock):\n    env = child_environment()\n    with lock:\n        subprocess.run(['x'], env=env)",
])
def test_guard_accepts_named_reads_and_ordinary_blocks(src):
    assert launch_violations(src) == [], src


def test_edge_sentinel_docker_over_ssh_keeps_the_agent(canaries, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "apps"))
    core = importlib.import_module("edge-sentinel.core")
    monkeypatch.setenv("DOCKER_HOST", "ssh://ops@crowdsec.invalid")
    env = core._docker_environment()
    assert env["SSH_AUTH_SOCK"] == canaries["SSH_AUTH_SOCK"] and env["DOCKER_HOST"] == "ssh://ops@crowdsec.invalid"
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    assert "SSH_AUTH_SOCK" not in core._docker_environment()             # a local daemon does not get the agent


def test_social_autopilot_psql_keeps_its_tls_settings(canaries, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "apps"))
    core = importlib.import_module("social-autopilot.core")
    monkeypatch.setattr(core, "PG_PASSWORD", "synthetic-" + "p" * 20)
    monkeypatch.setattr(core, "credentials_error", lambda: None)
    monkeypatch.setenv("PGSSLMODE", "verify-full")
    seen = _capture(monkeypatch, core)
    core._psql("select 1")
    assert seen["env"]["PGSSLMODE"] == "verify-full"
    _assert_no_canary(_child_sees(seen["env"]), canaries)


def test_pair_runner_keeps_the_proxy(canaries, monkeypatch):
    from agentic_os.mission import pair_real
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    rc, out, _ = pair_real._subprocess_run([sys.executable, "-c", DUMP])
    seen = json.loads(out)
    assert rc == 0 and seen["HTTPS_PROXY"] == "http://proxy.invalid:3128"
    _assert_no_canary(seen, canaries)


@pytest.mark.parametrize("src", [
    "import subprocess\nfrom os import environ as E\nsubprocess.run(['x'], env=child_environment(extra=E))",
    "import subprocess, os\nsubprocess.run(['x'], env=child_environment(extra=dict(getattr(os, 'environ'))))",
    "import subprocess, os\ndef f():\n    env = child_environment()\n    for k in os.environ:\n        env[k] = os.environ[k]\n    subprocess.run(['x'], env=env)",
    "import concurrent.futures\nconcurrent.futures.ProcessPoolExecutor(2)",
    "from concurrent.futures import ProcessPoolExecutor\nProcessPoolExecutor()",
])
def test_guard_rejects_round_two_forms(src):
    """Review round 2 (R2-1048-a)."""
    assert launch_violations(src) != [], src


@pytest.mark.parametrize("named,endpoint,agent", [("remote-ssh", "ssh://ops@host.invalid", True),
                                                  ("remote-tcp", "tcp://host.invalid:2376", False),
                                                  ("", "ssh://ops@host.invalid", True),      # `docker context use`
                                                  ("default", "unix:///var/run/docker.sock", False)])
def test_edge_sentinel_passes_the_agent_only_for_an_ssh_context(canaries, monkeypatch, named, endpoint, agent):
    """Review round 2 (R2-1048-b): the context's endpoint decides, including the current one from `docker context use`."""
    monkeypatch.syspath_prepend(str(ROOT / "apps"))
    core = importlib.import_module("edge-sentinel.core")
    monkeypatch.setattr(core, "_SSH_ENDPOINT_CACHE", {})
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    if named:
        monkeypatch.setenv("DOCKER_CONTEXT", named)
    else:
        monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    calls = []

    def fake(argv, **kw):
        calls.append(argv)
        assert "SSH_AUTH_SOCK" not in kw["env"]              # the probe itself never gets the agent
        if "show" in argv:
            return subprocess.CompletedProcess(argv, 0, "current-ctx\n", "")
        return subprocess.CompletedProcess(argv, 0, endpoint + "\n", "")
    monkeypatch.setattr(core.subprocess, "run", fake)
    env = core._docker_environment()
    assert ("SSH_AUTH_SOCK" in env) is agent and (named == "default" or any("inspect" in c for c in calls))
    core._docker_environment()
    assert len(calls) <= 2                                   # asked once per setting
