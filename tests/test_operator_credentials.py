"""The infra (terraform, ansible), sky and compliance operators give their tool only the credentials the deployment names
in AGENTIC_OS_<TOOL>_CREDENTIALS, read from the secret store for that launch (agentic_os.secrets.operator_env).

Synthetic canary secrets are planted in the parent environment; a real child reports the environment it received. A
named credential arrives under its name and with the value its reference resolves to; every other canary is absent; an
unreadable reference and an unnamed inherited credential each stop the launch with an error that names the setting and
the variable, and the tool is never started."""
from __future__ import annotations

import importlib
import json
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_os.secrets import operator_env as OE

ROOT = Path(__file__).resolve().parents[1]
DUMP = "import json, os, sys; sys.stdout.write(json.dumps(dict(os.environ)))"
_REAL_RUN = subprocess.run          # some tests replace subprocess.run; the reporting child still runs
CANARIES = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "ARM_CLIENT_SECRET", "GOOGLE_CREDENTIALS",
            "DIGITALOCEAN_TOKEN", "TF_VAR_db_password", "GITHUB_TOKEN", "OPENAI_API_KEY", "AGENTIC_OS_APPROVAL_SECRET",
            "VAULT_TOKEN", "RUNPOD_API_KEY", "SSH_AUTH_SOCK", "KUBECONFIG")


@pytest.fixture
def canaries(monkeypatch):
    planted = {}
    for name in CANARIES:
        planted[name] = "canary-" + secrets.token_hex(16)
        monkeypatch.setenv(name, planted[name])
    for tool in ("INFRA", "SKY", "COMPLIANCE"):
        monkeypatch.delenv(OE.setting_name(tool), raising=False)
        monkeypatch.delenv("AGENTIC_OS_CHILD_ENV_" + tool, raising=False)
    monkeypatch.delenv("REDEVOPS_LOCAL_TENANT", raising=False)
    return planted


def _app(monkeypatch, name):
    monkeypatch.syspath_prepend(str(ROOT / "apps"))
    return importlib.import_module(f"{name}.core")


def _named(monkeypatch, tool, **values):
    """Put each value in a source variable of this process and name it as ``env:<source>`` in the tool's setting."""
    pairs = []
    for name, value in values.items():
        src = f"RDO_TEST_SRC_{name}"
        monkeypatch.setenv(src, value)
        pairs.append(f"{name}=env:{src}")
    monkeypatch.setenv(OE.setting_name(tool), ",".join(pairs))


def _others_absent(seen: dict, planted: dict, named=()) -> None:
    blob = json.dumps(seen)
    for name, value in planted.items():
        if name not in named:
            assert name not in seen, f"{name} reached the tool"
        assert value not in blob, f"the inherited value of {name} reached the tool"
    assert not any(k.startswith("RDO_TEST_SRC_") for k in seen)       # the source variables themselves stay behind


# ── infra ─────────────────────────────────────────────────────────────────────────────────────────────

def test_infra_tool_gets_exactly_its_named_credentials(canaries, monkeypatch):
    core = _app(monkeypatch, "infra")
    key_id, key = "AKIA" + secrets.token_hex(8).upper(), "named-" + secrets.token_hex(16)
    _named(monkeypatch, "INFRA", AWS_ACCESS_KEY_ID=key_id, AWS_SECRET_ACCESS_KEY=key)
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    rc, out, err = core._run([sys.executable, "-c", DUMP])
    assert rc == 0, err
    seen = json.loads(out)
    assert seen["AWS_ACCESS_KEY_ID"] == key_id and seen["AWS_SECRET_ACCESS_KEY"] == key
    assert seen["AWS_REGION"] == "eu-west-1"                              # a non-secret setting still reaches it
    _others_absent(seen, canaries, named=("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"))


def test_infra_with_none_runs_with_no_credential(canaries, monkeypatch):
    core = _app(monkeypatch, "infra")
    monkeypatch.setenv("AGENTIC_OS_INFRA_CREDENTIALS", "none")
    rc, out, err = core._run([sys.executable, "-c", DUMP])
    assert rc == 0, err
    _others_absent(json.loads(out), canaries)


def test_infra_refuses_while_inherited_credentials_are_unnamed(canaries, monkeypatch):
    core = _app(monkeypatch, "infra")
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: pytest.fail("terraform started"))
    res = core.terraform_plan("aws", run=core._run) if core.TF_ROOT and (Path(core.TF_ROOT) / "envs" / "aws").is_dir() \
        else None
    rc, out, err = core._run(["terraform", "version"])
    assert rc == 126 and out == ""
    assert "AGENTIC_OS_INFRA_CREDENTIALS" in err and "AWS_SECRET_ACCESS_KEY" in err and "TF_VAR_db_password" in err
    assert all(v not in err for v in canaries.values())                  # names, never values
    if res is not None:
        assert res["status"] == "error" and "AGENTIC_OS_INFRA_CREDENTIALS" in json.dumps(res)


def test_infra_refuses_an_unreadable_reference_and_names_it(canaries, monkeypatch):
    core = _app(monkeypatch, "infra")
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: pytest.fail("terraform started"))
    monkeypatch.delenv("RDO_TEST_ABSENT", raising=False)
    monkeypatch.setenv("AGENTIC_OS_INFRA_CREDENTIALS", "AWS_SECRET_ACCESS_KEY=env:RDO_TEST_ABSENT")
    rc, _, err = core._run(["terraform", "version"])
    assert rc == 126 and "AGENTIC_OS_INFRA_CREDENTIALS: the reference for AWS_SECRET_ACCESS_KEY (item 1 of 1)" in err
    assert "could not be read" in err


@pytest.mark.parametrize("bad", ["AWS_SECRET_ACCESS_KEY", "=env:X", "AWS_SECRET_ACCESS_KEY=nocolon", "A=b:..\\x/y"])
def test_a_malformed_setting_is_refused(bad, canaries, monkeypatch):
    core = _app(monkeypatch, "infra")
    monkeypatch.setenv("AGENTIC_OS_INFRA_CREDENTIALS", bad)
    rc, _, err = core._run(["terraform", "version"])
    assert rc == 126 and "AGENTIC_OS_INFRA_CREDENTIALS" in err


def test_the_per_tool_name_setting_cannot_reach_a_credential(canaries, monkeypatch):
    core = _app(monkeypatch, "infra")
    monkeypatch.setenv("AGENTIC_OS_INFRA_CREDENTIALS", "none")
    monkeypatch.setenv("AGENTIC_OS_CHILD_ENV_INFRA", "AWS_SECRET_ACCESS_KEY")
    rc, _, err = core._run(["terraform", "version"])
    assert rc == 126 and "AGENTIC_OS_CHILD_ENV_INFRA" in err


def test_a_store_reference_is_read_through_the_broker_at_launch(canaries, monkeypatch):
    """Any reference goes through read_secret (the broker): a fake reader stands in for the KeePassXC database."""
    calls = []

    def read(ref, **kw):
        calls.append((ref, kw))
        return "from-the-store" if ref == "keepassxc:Redevops/do-token" else None
    env = OE.operator_environment("INFRA", environ={"PATH": "/usr/bin", "DIGITALOCEAN_TOKEN": "canary",
                                                    "AGENTIC_OS_INFRA_CREDENTIALS": "DIGITALOCEAN_TOKEN=keepassxc:Redevops/do-token"},
                                  read=read)
    assert env["DIGITALOCEAN_TOKEN"] == "from-the-store" and calls[0][1]["capability"] == "infra.run"


# ── sky ───────────────────────────────────────────────────────────────────────────────────────────────

def test_sky_tool_gets_exactly_its_named_credentials_and_refuses_unnamed_ones(canaries, monkeypatch):
    core = _app(monkeypatch, "sky")
    rc, _, err = core._run(["sky", "check"])
    assert rc == 126 and "AGENTIC_OS_SKY_CREDENTIALS" in err and "RUNPOD_API_KEY" in err
    token = "named-" + secrets.token_hex(16)
    _named(monkeypatch, "SKY", RUNPOD_API_KEY=token)
    rc, out, err = core._run([sys.executable, "-c", DUMP])
    assert rc == 0, err
    seen = json.loads(out)
    assert seen["RUNPOD_API_KEY"] == token
    _others_absent(seen, canaries, named=("RUNPOD_API_KEY",))


# ── compliance ────────────────────────────────────────────────────────────────────────────────────────

def test_compliance_scan_gets_its_settings_and_no_credential(canaries, tmp_path, monkeypatch):
    core = _app(monkeypatch, "compliance")
    script = tmp_path / "scan.sh"
    script.write_text("#!/bin/sh\nexit 1\n")
    monkeypatch.setattr(core, "SCAP_SCAN_SCRIPT", script)
    monkeypatch.setenv("SCAN_MODE", "image")
    monkeypatch.setenv("DOCKER_CONTEXT", "local-ctx")
    seen = {}

    def fake(argv, **kw):
        seen.update(kw["env"])
        return subprocess.CompletedProcess(argv, 1, "", "oscap error")
    monkeypatch.setattr(core.subprocess, "run", fake)
    res = core.scan()
    assert res["status"] == "error" and seen["SCAN_MODE"] == "image" and seen["DOCKER_CONTEXT"] == "local-ctx"
    child = json.loads(_REAL_RUN([sys.executable, "-c", DUMP], env=seen, capture_output=True, text=True).stdout)
    _others_absent(child, canaries)


def test_compliance_scan_refuses_an_unreadable_reference(canaries, tmp_path, monkeypatch):
    core = _app(monkeypatch, "compliance")
    script = tmp_path / "scan.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setattr(core, "SCAP_SCAN_SCRIPT", script)
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: pytest.fail("scan started"))
    monkeypatch.setenv("AGENTIC_OS_COMPLIANCE_CREDENTIALS", "REGISTRY_TOKEN=env:RDO_TEST_ABSENT")
    monkeypatch.delenv("RDO_TEST_ABSENT", raising=False)
    res = core.scan()
    assert res["status"] == "error" and "AGENTIC_OS_COMPLIANCE_CREDENTIALS: the reference for REGISTRY_TOKEN" in res["error"]
    assert core._SCAN_LOCK.acquire(blocking=False)                       # the lock was released
    core._SCAN_LOCK.release()


# ── review of #1046 (adversarial cases, pinned) ────────────────────────────────────────────────────────

def test_a_pasted_value_is_never_echoed_in_the_error(canaries, monkeypatch):
    """F-1046-1: the secret itself pasted where NAME=reference belongs (also one with '=' padding)."""
    for value in ("AKIA" + secrets.token_hex(10).upper(), "c2VjcmV0" + secrets.token_hex(6) + "==",
                  "OK_NAME=" + secrets.token_hex(12)):
        monkeypatch.setenv("AGENTIC_OS_INFRA_CREDENTIALS", value)
        with pytest.raises(OE.OperatorCredentialError) as e:
            OE.operator_environment("INFRA")
        assert all(part not in str(e.value) for part in value.split("=") if len(part) > 6)
        assert "AGENTIC_OS_INFRA_CREDENTIALS: item 1 of 1" in str(e.value)


@pytest.mark.parametrize("ref", ["keepasxc:Redevops/aws", "file:ns/p", "encrypted-file:ns/p"])
def test_a_store_that_cannot_be_opened_fails_closed_with_the_operator_error(canaries, monkeypatch, ref):
    """F-1046-2: an unknown backend (ValueError) or a store that is not set up (SecretAccessError) is the operator's error."""
    monkeypatch.delenv("REDEVOPS_SECRET_DIR", raising=False)
    monkeypatch.setenv("AGENTIC_OS_INFRA_CREDENTIALS", f"AWS_SECRET_ACCESS_KEY={ref}")
    try:
        OE.operator_environment("INFRA")
    except OE.OperatorCredentialError as e:
        assert "AWS_SECRET_ACCESS_KEY" in str(e)
    else:
        pytest.fail("a store that cannot be read gave an environment")


def test_infra_and_sky_return_not_run_on_a_store_error(canaries, monkeypatch):
    for app in ("infra", "sky"):
        core = _app(monkeypatch, app)
        monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: pytest.fail("the tool started"))
        monkeypatch.setenv(OE.setting_name(app.upper()), "X=typo:ns/p")
        rc, _, err = core._run(["tool"])
        assert rc == 126 and "not run" in err


def test_compliance_scan_lock_is_released_when_the_environment_cannot_be_built(canaries, tmp_path, monkeypatch):
    core = _app(monkeypatch, "compliance")
    script = tmp_path / "scan.sh"
    script.write_text("exit 0\n")
    monkeypatch.setattr(core, "SCAP_SCAN_SCRIPT", script)
    for bad in ("X=typo:ns/path", "not-a-pair"):
        monkeypatch.setenv("AGENTIC_OS_COMPLIANCE_CREDENTIALS", bad)
        res = core.scan()
        assert res["status"] == "error" and res["error"] != "scan already in progress"
        assert not core._SCAN_LOCK.locked()


@pytest.mark.parametrize("name", ["LD_PRELOAD", "BASH_ENV", "PYTHONPATH", "DYLD_INSERT_LIBRARIES", "NODE_OPTIONS"])
def test_a_credential_name_that_injects_code_is_refused(canaries, monkeypatch, name):
    """F-1046-3: compliance runs `bash scan.sh`, so BASH_ENV would be sourced."""
    monkeypatch.setenv("RDO_ADV_SRC", "/tmp/not-a-real-file")
    monkeypatch.setenv("AGENTIC_OS_COMPLIANCE_CREDENTIALS", f"{name}=env:RDO_ADV_SRC")
    with pytest.raises(OE.OperatorCredentialError, match="never passed"):
        OE.operator_environment("COMPLIANCE")


def test_ansible_ssh_agent_must_be_named_not_dropped_silently(monkeypatch):
    """F-1046-4: an ssh agent in the environment and no setting: refuse and say how to name it; named, it passes."""
    import os
    for k in list(os.environ):
        if k.startswith(("AWS_", "ARM_", "AZURE_", "GOOGLE_", "DIGITALOCEAN_", "TF_VAR_", "ANSIBLE_")):
            monkeypatch.delenv(k)
    monkeypatch.delenv("AGENTIC_OS_INFRA_CREDENTIALS", raising=False)
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.invalid")
    core = _app(monkeypatch, "infra")
    rc, _, err = core._run(["ansible-playbook", "x"])
    assert rc == 126 and "SSH_AUTH_SOCK" in err and "AGENTIC_OS_INFRA_CREDENTIALS" in err
    monkeypatch.setenv("AGENTIC_OS_INFRA_CREDENTIALS", "SSH_AUTH_SOCK=env:SSH_AUTH_SOCK")
    rc, out, err = core._run([sys.executable, "-c", DUMP])
    assert rc == 0, err
    assert json.loads(out)["SSH_AUTH_SOCK"] == "/tmp/agent.invalid"
