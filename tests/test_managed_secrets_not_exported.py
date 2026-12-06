"""The managed platform secrets stay out of the environment (secrets.bootstrap): ``ensure_secrets`` keeps the values it
resolves in memory, every consumer reads them by name with ``managed_secret``, a launcher that needs them passes them by
name, and on Windows no User environment variable is written and the ones earlier versions wrote are removed, each only
when its value matches the stored one, and checked afterwards.

All values are synthetic. The real-registry test runs only on a Windows runner that sets RDO_WINDOWS_USER_ENV_TEST=1."""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys

import pytest

from agentic_os import cli
from agentic_os.secrets import bootstrap as bs
from agentic_os.secrets.managed import APPROVAL, MANAGED, NAMES, OUTREACH, TWENTY

DUMP = "import json, os, sys; sys.stdout.write(json.dumps(dict(os.environ)))"


def _values():
    return {APPROVAL: secrets.token_hex(32), TWENTY: secrets.token_hex(32), OUTREACH: "operator:" + secrets.token_urlsafe(24)}


@pytest.fixture
def stored(tmp_path, monkeypatch):
    """A secrets file holding synthetic values, pointed at by REDEVOPS_SECRETS_FILE; no managed name in the environment."""
    vals = _values()
    f = tmp_path / "secrets.env"
    f.write_text("".join(f"{k}={v}\n" for k, v in vals.items()))
    monkeypatch.setenv("REDEVOPS_SECRETS_FILE", str(f))
    monkeypatch.setenv("REDEVOPS_SECRETS_AUTO", "1")
    for n in NAMES:
        monkeypatch.delenv(n, raising=False)
    return vals


def _ensure(tmp_path, **kw):
    kw.setdefault("keyring", None)
    kw.setdefault("home", tmp_path)
    kw.setdefault("platform", "linux")
    env = {"HOME": str(tmp_path), "REDEVOPS_SECRETS_FILE": os.environ["REDEVOPS_SECRETS_FILE"],
           "APPDATA": str(tmp_path / "AppData")}
    return bs.ensure_secrets(environ=env, **kw)


# ── nothing is exported ───────────────────────────────────────────────────────────────────────────────

def test_ensure_secrets_resolves_into_memory_and_exports_nothing(stored, tmp_path):
    before = dict(os.environ)
    assert _ensure(tmp_path) is not None
    assert dict(os.environ) == before
    for name, value in stored.items():
        assert name not in os.environ
        assert bs.managed_secret(name) == value


def test_a_child_that_inherits_the_whole_environment_sees_no_managed_secret(stored, tmp_path):
    _ensure(tmp_path)
    seen = json.loads(subprocess.run([sys.executable, "-c", DUMP], env=dict(os.environ), capture_output=True, text=True,
                                     timeout=60).stdout)
    for name, value in stored.items():
        assert name not in seen and all(value not in v for v in seen.values()), name


def test_values_resolved_from_the_keyring_are_kept_in_memory_only(tmp_path, monkeypatch):
    class KR:
        d = {}

        def get_password(self, s, n):
            return self.d.get((s, n))

        def set_password(self, s, n, v):
            self.d[(s, n)] = v
    monkeypatch.setenv("REDEVOPS_SECRETS_FILE", str(tmp_path / "secrets.env"))
    monkeypatch.setenv("REDEVOPS_SECRETS_AUTO", "1")
    for n in NAMES:
        monkeypatch.delenv(n, raising=False)
    kr = KR()
    _ensure(tmp_path, keyring=kr)
    (tmp_path / "secrets.env").unlink()                                  # only the keyring and memory hold them now
    for n in NAMES:
        assert n not in os.environ and bs.managed_secret(n) == kr.d[("redevops", n)]


def test_the_stored_value_wins_over_a_stale_environment_variable(stored, tmp_path, monkeypatch, caplog):
    """Review F-1049-1: a variable of the same name (a stale Windows User variable, an old export) never overrides the
    stored value; the mismatch is logged once, by name."""
    _ensure(tmp_path)
    monkeypatch.setattr(bs, "_MISMATCH_WARNED", set())
    monkeypatch.setenv(APPROVAL, "e" * 64)
    with caplog.at_level("WARNING", logger="agentic_os.secrets"):
        assert bs.managed_secret(APPROVAL) == stored[APPROVAL]
        assert bs.managed_secret(APPROVAL) == stored[APPROVAL]
    assert caplog.text.count("differs from the stored value") == 1 and "e" * 64 not in caplog.text
    assert bs.managed_secret(APPROVAL, environ={}) == stored[APPROVAL]


def test_the_environment_is_used_when_nothing_is_stored(tmp_path, monkeypatch):
    """A container receives the secret from its deployment and has no secrets file."""
    monkeypatch.setenv("REDEVOPS_SECRETS_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv(APPROVAL, "c" * 64)
    assert bs.managed_secret(APPROVAL) == "c" * 64


def test_an_unconfigured_secret_is_empty_and_the_gates_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("REDEVOPS_SECRETS_FILE", str(tmp_path / "absent.env"))
    for n in (*NAMES, "OPERATOR_BASIC_AUTH", "OPERATOR_BASIC_AUTH_USER", "OPERATOR_BASIC_AUTH_PASS"):
        monkeypatch.delenv(n, raising=False)
    from agentic_os.app_kit import route_authz
    from agentic_os.mission import approval, profile
    assert bs.managed_secret(APPROVAL) == "" and bs.managed_environment() == {}
    assert route_authz.operator_credential() == ("", "")
    assert approval.mint_approval_token(None, operator="o", capability="c", mission_id="m", node_id="n", inputs={},
                                        marker={"approved": True}) is None
    assert any(APPROVAL in p for p in profile.check_environment())


# ── every consumer still gets its secret ──────────────────────────────────────────────────────────────

def test_approval_tokens_sign_and_verify_with_the_resolved_secret(stored, tmp_path):
    from agentic_os.mission import approval
    _ensure(tmp_path)
    (tmp_path / "secrets.env").unlink()                                  # memory only: the value ensure_secrets resolved
    tok = approval.mint_approval_token(None, operator="o", capability="c", mission_id="m", node_id="n", inputs={"a": 1},
                                       marker={"approved": True})
    assert tok and approval.verify_approval_token(None, tok, operator="o", capability="c", mission_id="m", node_id="n",
                                                  inputs={"a": 1}) is not None
    assert approval._secret_bytes() == stored[APPROVAL].encode()


def test_the_production_check_sees_the_resolved_approval_secret(stored, tmp_path):
    from agentic_os.mission import profile
    _ensure(tmp_path)
    assert not any(APPROVAL in p for p in profile.check_environment())
    assert any(APPROVAL in p for p in profile.check_environment({}))  # an explicit environment stays pure


def test_the_operator_basic_auth_gate_reads_the_managed_credential(stored, tmp_path, monkeypatch):
    from agentic_os.app_kit import route_authz
    for n in ("OPERATOR_BASIC_AUTH", "OPERATOR_BASIC_AUTH_USER", "OPERATOR_BASIC_AUTH_PASS"):
        monkeypatch.delenv(n, raising=False)
    _ensure(tmp_path)
    user, pw = route_authz.operator_credential()
    assert f"{user}:{pw}" == stored[OUTREACH]
    monkeypatch.setenv("OPERATOR_BASIC_AUTH", "own:credential-set-by-the-deployment")
    assert route_authz.operator_credential() == ("own", "credential-set-by-the-deployment")


@pytest.mark.parametrize("module,func", [("billing.gate", "operator_credential"), ("books.gate", "operator_credential"),
                                         ("compliance.gate", "operator_credential")])
def test_the_app_gates_read_the_managed_credential(stored, tmp_path, monkeypatch, module, func):
    import importlib
    apps = os.path.join(os.path.dirname(__file__), "..", "apps")
    monkeypatch.syspath_prepend(apps)
    for n in ("OPERATOR_BASIC_AUTH", "OPERATOR_BASIC_AUTH_USER", "OPERATOR_BASIC_AUTH_PASS"):
        monkeypatch.delenv(n, raising=False)
    _ensure(tmp_path)
    mod = importlib.import_module(module)
    got = getattr(mod, func)()
    assert (":".join(got) if isinstance(got, tuple) else got) == stored[OUTREACH]


def test_docker_compose_gets_the_managed_secrets_by_name(stored, tmp_path, monkeypatch):
    from agentic_os import fleet as F
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw.get("env") or {})
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(F.shutil, "which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr(F.subprocess, "run", fake_run)
    _ensure(tmp_path)
    fl = F.Fleet.__new__(F.Fleet)
    fl.workdir = tmp_path
    fl._compose(type("M", (), {"name": "m"})(), "up", "-d", cwd=tmp_path)
    for name, value in stored.items():
        assert seen.get(name) == value
    assert all(n not in os.environ for n in NAMES)


# ── Windows: no User environment variables, and the migration ──────────────────────────────────────────

class FakeUserEnv:
    """HKCU\\Environment for the tests: the runner's PowerShell removal deletes from it (unless told to fail)."""

    def __init__(self, values=None, removable=True):
        self.values, self.removable, self.calls = dict(values or {}), removable, []

    def get(self, name):
        return self.values.get(name)

    def runner(self, argv, env):
        self.calls.append((list(argv), dict(env or {})))
        if argv[0] == "powershell" and self.removable:
            self.values.pop((env or {}).get("RDV_N"), None)
        return 0


def _win(tmp_path, fake, vals=None):
    b = bs.Bootstrap(environ={"HOME": str(tmp_path), "APPDATA": str(tmp_path / "AppData")}, platform="win32",
                     keyring=None, home=tmp_path, runner=fake.runner, user_env=fake.get)
    if vals:
        bs._write_file_values(b.file, vals)
    return b


def test_init_and_rotate_on_windows_write_no_user_environment_variable(tmp_path):
    fake = FakeUserEnv()
    b = _win(tmp_path, fake)
    b.init()
    b.rotate(APPROVAL)
    assert fake.values == {}
    assert not any("RDV_V" in env for _, env in fake.calls)


def test_the_migration_removes_only_variables_whose_value_matches_and_checks_each(tmp_path):
    vals = _values()
    fake = FakeUserEnv({APPROVAL: vals[APPROVAL], TWENTY: "set-by-the-user-" + "x" * 40, "UNRELATED_TOKEN": "keep"})
    b = _win(tmp_path, fake, vals)
    rows = {r["name"]: r for r in b.migrate_windows_user_env()}
    assert rows[APPROVAL]["result"] == "removed" and APPROVAL not in fake.values
    assert rows[TWENTY]["result"] == "kept" and fake.values[TWENTY].startswith("set-by-the-user-")
    assert "different value" in rows[TWENTY]["message"] and "SetEnvironmentVariable" in rows[TWENTY]["message"]
    assert OUTREACH not in rows                                          # nothing there: nothing reported
    assert fake.values["UNRELATED_TOKEN"] == "keep"
    for argv, env in fake.calls:                                         # the value never travels, only the name
        assert set(env) <= {"RDV_N"} and not any(v in " ".join(argv) for v in vals.values())
    text = json.dumps(list(rows.values()))
    assert all(v not in text for v in vals.values())                      # the messages carry no value


def test_a_removal_that_did_not_happen_is_reported_as_failed(tmp_path):
    vals = _values()
    fake = FakeUserEnv({APPROVAL: vals[APPROVAL]}, removable=False)
    b = _win(tmp_path, fake, vals)
    [row] = b.migrate_windows_user_env()
    assert row["result"] == "failed" and APPROVAL in fake.values


def test_a_variable_with_nothing_stored_to_compare_is_kept(tmp_path):
    fake = FakeUserEnv({APPROVAL: "a" * 64})
    [row] = _win(tmp_path, fake).migrate_windows_user_env()
    assert row["result"] == "kept" and "no value to compare" in row["message"] and fake.values[APPROVAL] == "a" * 64


def test_rotate_fails_and_rotates_nothing_when_the_old_user_variable_cannot_be_removed(tmp_path, capsys):
    """Review F-1049-1: the stale variable would override the new value for every program started later."""
    import argparse
    vals = _values()
    fake = FakeUserEnv({APPROVAL: vals[APPROVAL]}, removable=False)
    b = _win(tmp_path, fake, vals)
    rc = cli._secrets_cmd(argparse.Namespace(scmd="rotate", name=APPROVAL, yes=True), b=b)
    err = capsys.readouterr().err
    assert rc != 0 and APPROVAL in err and "was not rotated" in err and vals[APPROVAL] not in err
    assert bs.read_secrets_file(b.file)[APPROVAL] == vals[APPROVAL]     # nothing changed


def test_rotate_refuses_while_a_user_variable_with_another_value_overrides_it(tmp_path):
    """The user's own variable is never removed (review: holds); rotating under it would have no effect, so it refuses."""
    vals = _values()
    fake = FakeUserEnv({APPROVAL: "user-own-" + "z" * 50})
    b = _win(tmp_path, fake, vals)
    with pytest.raises(bs.SecretsError, match="was not rotated"):
        b.rotate(APPROVAL)
    assert fake.values[APPROVAL] == "user-own-" + "z" * 50
    assert bs.read_secrets_file(b.file)[APPROVAL] == vals[APPROVAL]


def test_the_migration_compares_against_the_file_not_a_different_keyring_value(tmp_path):
    vals = _values()

    class KR:
        def get_password(self, svc, name):
            return "keyring-" + name if name == APPROVAL else None

        def set_password(self, *a):
            pass
    fake = FakeUserEnv({APPROVAL: "keyring-" + APPROVAL})
    b = bs.Bootstrap(environ={"HOME": str(tmp_path), "APPDATA": str(tmp_path / "AppData")}, platform="win32",
                     keyring=KR(), home=tmp_path, runner=fake.runner, user_env=fake.get)
    bs._write_file_values(b.file, vals)
    b.migrate_windows_user_env()
    assert APPROVAL in fake.values


def test_products_registry_env_reference_to_a_managed_secret_still_resolves(stored, tmp_path):
    """Review F-1049-3: a registry entry `approval_secret_env: AGENTIC_OS_APPROVAL_SECRET`."""
    from agentic_os.products import client as PC
    _ensure(tmp_path)
    assert PC._read_secret("", APPROVAL) == stored[APPROVAL]


def test_the_docs_say_the_unix_shell_block_still_exports(tmp_path):
    """Review F-1049-2: the rc block (`set -a; . secrets.env`) is unchanged pending an owner decision; the docs must say
    exactly that, and not claim that no child inherits the secrets."""
    from pathlib import Path
    assert "set -a" in bs.shell_block("$HOME/.config/redevops/secrets.env")
    text = (Path(__file__).resolve().parents[1] / "docs" / "SECRETS.md").read_text(encoding="utf-8")
    assert "still exports" in text and "no child process inherits it" not in text


def test_rotate_on_windows_removes_the_old_user_variable(tmp_path):
    vals = _values()
    fake = FakeUserEnv({APPROVAL: vals[APPROVAL]})
    b = _win(tmp_path, fake, vals)
    new = b.rotate(APPROVAL)
    assert APPROVAL not in fake.values and bs.read_secrets_file(b.file)[APPROVAL] == new


def test_ensure_secrets_on_windows_migrates_and_drops_the_inherited_copy(stored, tmp_path, monkeypatch, caplog):
    fake = FakeUserEnv({APPROVAL: stored[APPROVAL], TWENTY: "set-by-the-user-" + "y" * 40})
    monkeypatch.setenv(APPROVAL, stored[APPROVAL])                       # what the process inherited from the User variable
    env = {"HOME": str(tmp_path), "APPDATA": str(tmp_path / "AppData"), "REDEVOPS_SECRETS_FILE": os.environ["REDEVOPS_SECRETS_FILE"]}
    with caplog.at_level("INFO", logger="agentic_os.secrets"):
        assert bs.ensure_secrets(environ=env, platform="win32", keyring=None, home=tmp_path, runner=fake.runner,
                                 user_env=fake.get) is not None
    assert APPROVAL not in fake.values and APPROVAL not in os.environ
    assert bs.managed_secret(APPROVAL) == stored[APPROVAL]
    assert fake.values[TWENTY].startswith("set-by-the-user-")
    assert "removed the User environment variable" in caplog.text and "different value" in caplog.text
    assert all(v not in caplog.text for v in stored.values())


def test_the_migrate_env_command(tmp_path, capsys):
    import argparse
    vals = _values()
    fake = FakeUserEnv({APPROVAL: vals[APPROVAL]})
    args = argparse.Namespace(scmd="migrate-env")
    assert cli._secrets_cmd(args, b=_win(tmp_path, fake, vals)) == 0
    out = capsys.readouterr().out
    assert "removed" in out and APPROVAL in out and vals[APPROVAL] not in out
    assert cli._secrets_cmd(args, b=_win(tmp_path, FakeUserEnv({APPROVAL: vals[APPROVAL]}, removable=False), vals)) == 1
    assert "failed" in capsys.readouterr().out
    assert cli._secrets_cmd(args, b=bs.Bootstrap(environ={"HOME": str(tmp_path)}, platform="linux", keyring=None,
                                                 home=tmp_path)) == 0
    assert "nothing to do" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "win32" or os.environ.get("RDO_WINDOWS_USER_ENV_TEST") != "1",
                    reason="writes HKCU\\Environment: Windows CI runner only (RDO_WINDOWS_USER_ENV_TEST=1)")
def test_real_windows_user_environment_migration(tmp_path):
    """On a real Windows host: plant the User variables an earlier version would have written (synthetic values), run the
    migration through the real PowerShell runner and the real registry reader, and read the registry back."""
    import winreg
    vals = _values()
    other = "set-by-the-user-" + secrets.token_hex(20)

    def put(name, value):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)

    def drop(name):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, name)
        except FileNotFoundError:
            pass
    try:
        put(APPROVAL, vals[APPROVAL])
        put(TWENTY, other)
        b = bs.Bootstrap(environ={"HOME": str(tmp_path), "APPDATA": str(tmp_path / "AppData")}, keyring=None, home=tmp_path)
        assert b.plat == "windows"
        bs._write_file_values(b.file, vals, windows=True)
        rows = {r["name"]: r for r in b.migrate_windows_user_env()}
        assert rows[APPROVAL]["result"] == "removed", rows
        assert bs._windows_user_env(APPROVAL) is None
        assert rows[TWENTY]["result"] == "kept" and bs._windows_user_env(TWENTY) == other
        b.init()                                                         # init writes no User variable
        assert bs._windows_user_env(OUTREACH) is None and bs._windows_user_env(APPROVAL) is None
    finally:
        for n in NAMES:
            drop(n)


# ── review round 2 (R2-1049-a): `secrets get` / `list` use the runtime's precedence ─────────────────────

def _cli_b(tmp_path, env, vals=None):
    b = bs.Bootstrap(environ={"HOME": str(tmp_path), "REDEVOPS_SECRETS_FILE": str(tmp_path / "s.env"), **env},
                     platform="linux", keyring=None, home=tmp_path)
    if vals:
        bs._write_file_values(b.file, vals)
    return b


def test_secrets_get_prints_the_value_the_runtime_uses_and_says_when_the_env_differs(tmp_path, capsys):
    import argparse
    vals = _values()
    stale = "operator:" + "s" * 30
    b = _cli_b(tmp_path, {OUTREACH: stale, APPROVAL: vals[APPROVAL]}, vals)
    assert cli._secrets_cmd(argparse.Namespace(scmd="get", name=OUTREACH, as_header=False, decode=False), b=b) == 0
    o = capsys.readouterr()
    assert o.out.strip() == vals[OUTREACH]
    assert f"environment variable {OUTREACH} differs" in o.err and stale not in o.err
    assert cli._secrets_cmd(argparse.Namespace(scmd="get", name=OUTREACH, as_header=True, decode=False), b=b) == 0
    assert capsys.readouterr().out.strip() == bs.basic_header(vals[OUTREACH])   # the header a caller needs
    assert cli._secrets_cmd(argparse.Namespace(scmd="get", name=APPROVAL, as_header=False, decode=False), b=b) == 0
    assert "differs" not in capsys.readouterr().err                       # same value: no note


def test_secrets_get_uses_the_environment_when_nothing_is_stored(tmp_path, capsys):
    import argparse
    b = _cli_b(tmp_path, {APPROVAL: "c" * 64})
    assert cli._secrets_cmd(argparse.Namespace(scmd="get", name=APPROVAL, as_header=False, decode=False), b=b) == 0
    o = capsys.readouterr()
    assert o.out.strip() == "c" * 64 and "differs" not in o.err


def test_secrets_list_shows_the_used_source_and_a_differing_env_by_name(tmp_path, capsys):
    import argparse
    vals = _values()
    stale = "e" * 64
    b = _cli_b(tmp_path, {APPROVAL: stale}, vals)
    rows = {r["name"]: r for r in b.status_rows()}
    assert rows[APPROVAL]["used"] == "file" and rows[APPROVAL]["env_differs"] and rows[APPROVAL]["where"] == ["file", "env"]
    assert cli._secrets_cmd(argparse.Namespace(scmd="list"), b=b) == 0
    out = capsys.readouterr().out
    assert "used=file" in out and f"environment variable {APPROVAL} differs" in out and stale not in out
