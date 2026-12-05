"""The child-process environment allowlist (agentic_os._platform.child_env) and the launch sites that use it.

Synthetic canary secrets are planted in the parent environment; a real child process reports its whole environment and
the canaries must be absent from it, by name and by value. These are finite canary tests: they show that the named
launch sites do not pass these variables on, not that no secret can ever reach a child (an allowlist is not isolation).
"""
from __future__ import annotations

import ast
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_os._platform import child_env as CE
from agentic_os._platform.child_env import child_environment, looks_like_credential

ROOT = Path(__file__).resolve().parents[1]
_REAL_RUN = subprocess.run       # the launch-site tests replace subprocess.run; the real child still runs
DUMP = "import json, os, sys; sys.stdout.write(json.dumps(dict(os.environ)))"

#: names an inherited secret typically has on a developer machine or a server (values are synthetic canaries)
CANARY_NAMES = ("AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "GITHUB_TOKEN", "GHCR_TOKEN", "STRIPE_SECRET_KEY",
                "TF_VAR_openai_api_key", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "VAULT_TOKEN", "AGENTIC_OS_APPROVAL_SECRET",
                "AGENTIC_OS_CONTROL_TOKEN", "CLOUDFLARE_API_TOKEN", "PROXMOX_PASSWORD", "RDO_TEST_KEEPASS_PW")
#: routes to a credential: an agent socket, credential file locations, a daemon socket
ROUTE_NAMES = ("SSH_AUTH_SOCK", "KUBECONFIG", "DOCKER_HOST", "DOCKER_CONFIG", "GPG_AGENT_INFO")


@pytest.fixture
def canaries(monkeypatch):
    planted = {}
    for name in CANARY_NAMES + ROUTE_NAMES:
        value = "canary-" + secrets.token_hex(16)
        monkeypatch.setenv(name, value)
        planted[name] = value
    return planted


def _child_sees(env) -> dict:
    out = _REAL_RUN([sys.executable, "-c", DUMP], env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _assert_no_canary(seen: dict, planted: dict) -> None:
    upper = {k.upper() for k in seen}
    for name, value in planted.items():
        assert name.upper() not in upper, f"{name} reached the child"
        assert all(value not in v for v in seen.values()), f"the value of {name} reached the child"


# ── the helper ────────────────────────────────────────────────────────────────────────────────────────────

def test_a_real_child_gets_none_of_the_planted_secrets(canaries):
    seen = _child_sees(child_environment())
    _assert_no_canary(seen, canaries)
    assert seen.get("PATH")


def test_base_names_are_kept_and_nothing_else(monkeypatch):
    parent = {"PATH": "/opt/x/bin:/usr/bin", "HOME": "/home/u", "LANG": "C.UTF-8", "TMPDIR": "/tmp/u",
              "SOME_APP_SETTING": "1", "GITHUB_TOKEN": "canary"}
    monkeypatch.setattr(CE, "_WINDOWS", False)
    assert child_environment(environ=parent) == {"PATH": "/opt/x/bin:/usr/bin", "HOME": "/home/u", "LANG": "C.UTF-8",
                                                 "TMPDIR": "/tmp/u"}


def test_named_passthrough_and_extra(monkeypatch):
    monkeypatch.setattr(CE, "_WINDOWS", False)
    parent = {"PATH": "/usr/bin", "SOME_APP_SETTING": "1", "OTHER": "2"}
    env = child_environment(environ=parent, passthrough=("SOME_APP_SETTING", "ABSENT"), extra={"PYTHONPATH": "/src"})
    assert env == {"PATH": "/usr/bin", "SOME_APP_SETTING": "1", "PYTHONPATH": "/src"}


@pytest.mark.parametrize("name", CANARY_NAMES + ROUTE_NAMES + ("LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "MY_SERVICE_DSN",
                                                               "XAUTHORITY", "npm_config_auth"))
def test_a_credential_name_cannot_be_passed_through(name):
    assert looks_like_credential(name)
    with pytest.raises(ValueError, match="cannot be passed through"):
        child_environment(passthrough=(name,), environ={})


@pytest.mark.parametrize("name", ("PATH", "HOME", "LANG", "PYTHONPATH", "PROJECTS_PORT", "PLAYWRIGHT_BROWSERS_PATH"))
def test_ordinary_names_are_not_mistaken_for_credentials(name):
    assert not looks_like_credential(name)


def test_extra_is_the_explicit_route_for_a_value_the_child_needs(monkeypatch):
    monkeypatch.setattr(CE, "_WINDOWS", False)
    assert child_environment(environ={}, extra={"TOOL_TOKEN": "x"}) == {"PATH": "/usr/bin:/bin", "TOOL_TOKEN": "x"}


def test_home_can_be_left_out(monkeypatch):
    monkeypatch.setattr(CE, "_WINDOWS", False)
    assert "HOME" not in child_environment(environ={"HOME": "/home/u", "PATH": "/usr/bin"}, home=False)


def test_windows_names_are_case_insensitive_and_system_variables_are_kept(monkeypatch):
    monkeypatch.setattr(CE, "_WINDOWS", True)
    parent = {"Path": r"C:\Windows\System32", "SystemRoot": r"C:\Windows", "USERPROFILE": r"C:\Users\u",
              "GITHUB_TOKEN": "canary"}
    env = child_environment(environ=parent)
    assert env == {"PATH": r"C:\Windows\System32", "SYSTEMROOT": r"C:\Windows", "USERPROFILE": r"C:\Users\u"}
    assert "USERPROFILE" not in child_environment(environ=parent, home=False)


# ── the launch sites ──────────────────────────────────────────────────────────────────────────────────────

def test_keepassxc_cli_runner_gets_neither_the_master_password_variable_nor_other_secrets(canaries):
    from agentic_os.secrets import keepassxc
    code, out, err = keepassxc._subprocess_runner([sys.executable, "-c", DUMP], "")
    assert code == 0, err
    _assert_no_canary(json.loads(out), canaries)


def test_keepassxc_store_still_unlocks_through_stdin(canaries, tmp_path):
    """The store reads the password from the NAMED variable itself and sends it on stdin; the CLI child is the one
    that must not see the variable. A fake CLI records what it received."""
    from agentic_os.secrets.keepassxc import KeePassXCSecretStore
    from runtime_contracts.protocol.secrets import SecretRef
    seen = {}

    def runner(args, stdin):
        seen["stdin"] = stdin
        return 0, "value-from-db\n", ""
    store = KeePassXCSecretStore(str(tmp_path / "db.kdbx"), password_env="RDO_TEST_KEEPASS_PW", runner=runner)
    store._read(SecretRef(provider="keepassxc", namespace="Redevops", path="LLM"))
    assert seen["stdin"].startswith(canaries["RDO_TEST_KEEPASS_PW"])


def test_libreoffice_engine_launch_gets_the_allowlisted_environment(canaries, tmp_path, monkeypatch):
    from agentic_os.integrations import libreoffice_app as LO
    captured = {}

    def fake_run(cmd, **kw):
        captured.update(kw)
        out = tmp_path / "out" / "in.pdf"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"%PDF")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(LO.subprocess, "run", fake_run)
    src = tmp_path / "in.docx"
    src.write_bytes(b"x")
    LO.SofficeEngine(binary="soffice").convert(str(src), "pdf", str(tmp_path / "out"))
    assert "env" in captured and captured["env"] is not None
    _assert_no_canary(_child_sees(captured["env"]), canaries)


def test_capability_inventory_probe_gets_the_allowlisted_environment(canaries, tmp_path, monkeypatch):
    from agentic_os.app_kit import capability_inventory as CI
    captured = {}

    def fake_run(cmd, **kw):
        captured.update(kw)
        return subprocess.CompletedProcess(cmd, 0, CI._RECORD + "{}\n", "")
    monkeypatch.setattr(CI.subprocess, "run", fake_run)
    CI.probe(tmp_path, "someapp")
    env = captured["env"]
    assert env["AGENTIC_OS_PERMISSIONS"] == "off" and env["PYTHONPATH"] == str(tmp_path) and env.get("HOME")
    _assert_no_canary(_child_sees(env), canaries)


@pytest.mark.parametrize("rel", ["agentic_os/secrets/keepassxc.py", "agentic_os/integrations/libreoffice_app.py",
                                 "agentic_os/app_kit/capability_inventory.py"])
def test_every_launch_in_these_modules_names_its_environment(rel):
    """A new subprocess call in these modules without ``env=`` would inherit everything again."""
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    launches = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr in ("run", "Popen", "check_output", "check_call", "call")
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess"]
    assert launches, rel
    for call in launches:
        assert any(k.arg == "env" for k in call.keywords), f"{rel}:{call.lineno} launches without env="


@pytest.mark.skipif(not os.environ.get("PATH") or not __import__("shutil").which("keepassxc-cli"),
                    reason="keepassxc-cli not installed")
def test_real_keepassxc_cli_starts_with_the_allowlisted_environment():
    """Opt-in by presence: the real CLI starts and answers --version (no database is opened)."""
    import shutil
    out = subprocess.run([shutil.which("keepassxc-cli"), "--version"], env=child_environment(), capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0 and out.stdout.strip()
