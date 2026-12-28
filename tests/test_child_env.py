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
from agentic_os._platform.child_env import child_environment, configured_passthrough, looks_like_credential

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


INJECTION_CASES = ("LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_FALLBACK_LIBRARY_PATH",
                   "DYLD_FRAMEWORK_PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "NODE_OPTIONS", "BASH_ENV",
                   "PERL5OPT", "JAVA_TOOL_OPTIONS", "GIT_SSH_COMMAND", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_GLOBAL")
CREDENTIAL_CASES = ("MYSQL_PWD", "PGPASSFILE", "DATABASE_URL", "REDIS_URL", "RCLONE_CONFIG_PASS", "SSL_KEY_FILE",
                    "MY_SERVICE_DSN", "XAUTHORITY", "npm_config_auth", "NPM_CONFIG__AUTH", "AWS_SESSION_TOKEN",
                    "HF_TOKEN", "TF_VAR_region", "OP_SESSION_my", "DIGITALOCEAN_ACCESS_TOKEN", "XDG_RUNTIME_DIR",
                    "DBUS_SESSION_BUS_ADDRESS", "AWS_SHARED_CREDENTIALS_FILE", "GOOGLE_APPLICATION_CREDENTIALS")


@pytest.mark.parametrize("name", CANARY_NAMES + ROUTE_NAMES + INJECTION_CASES + CREDENTIAL_CASES)
def test_a_credential_route_or_injection_name_cannot_be_passed_through(name):
    assert looks_like_credential(name)
    with pytest.raises(ValueError, match="cannot be passed through"):
        child_environment(passthrough=(name,), environ={})


@pytest.mark.parametrize("name", ("PATH", "HOME", "LANG", "PROJECTS_PORT", "PLAYWRIGHT_BROWSERS_PATH", "HF_HOME",
                                  "DO_NOT_TRACK", "XDG_SESSION_TYPE", "AWS_REGION", "GITHUB_ACTIONS", "NPM_CONFIG_CACHE",
                                  "AUTHOR_NAME", "OP_MODE", "FONTCONFIG_FILE", "FONTCONFIG_PATH", "SAL_USE_VCLPLUGIN",
                                  "JAVA_HOME", "HTTPS_PROXY"))
def test_ordinary_names_are_not_mistaken_for_credentials(name):
    assert not looks_like_credential(name)


@pytest.mark.parametrize("bad", ("", "FOO=BAR", "FOO\x00BAR"))
def test_malformed_names_are_refused(bad):
    with pytest.raises(ValueError):
        child_environment(passthrough=(bad,), environ={"FOO=BAR": "x"})
    with pytest.raises(ValueError):
        child_environment(extra={bad: "x"}, environ={})


def test_windows_extra_never_duplicates_a_case_variant(monkeypatch):
    monkeypatch.setattr(CE, "_WINDOWS", True)
    env = child_environment(environ={"Path": r"C:\Windows"}, extra={"Path": r"C:\Tools"}, passthrough=("Some_Setting",))
    assert [k for k in env if k.upper() == "PATH"] == ["PATH"] and env["PATH"] == r"C:\Tools"


# ── the per-tool setting ─────────────────────────────────────────────────────────────────────────────────

def test_the_setting_is_off_by_default():
    assert configured_passthrough("SOFFICE", environ={}) == ()


def test_the_setting_adds_named_variables_for_one_tool_only(monkeypatch):
    monkeypatch.setattr(CE, "_WINDOWS", False)
    parent = {"PATH": "/usr/bin", "AGENTIC_OS_CHILD_ENV_SOFFICE": "FONTCONFIG_FILE, SAL_USE_VCLPLUGIN JAVA_HOME",
              "FONTCONFIG_FILE": "/etc/fonts/x.conf", "SAL_USE_VCLPLUGIN": "svp", "JAVA_HOME": "/opt/jdk"}
    names = configured_passthrough("soffice", environ=parent)
    assert names == ("FONTCONFIG_FILE", "SAL_USE_VCLPLUGIN", "JAVA_HOME")
    env = child_environment(passthrough=names, environ=parent)
    assert env == {"PATH": "/usr/bin", "FONTCONFIG_FILE": "/etc/fonts/x.conf", "SAL_USE_VCLPLUGIN": "svp",
                   "JAVA_HOME": "/opt/jdk"}
    assert configured_passthrough("KEEPASSXC", environ=parent) == ()


@pytest.mark.parametrize("name", ("GITHUB_TOKEN", "LD_LIBRARY_PATH", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
                                  "PYTHONPATH"))
def test_the_setting_cannot_override_the_refusal_rules(name):
    with pytest.raises(ValueError, match="AGENTIC_OS_CHILD_ENV_KEEPASSXC"):
        configured_passthrough("KEEPASSXC", environ={"AGENTIC_OS_CHILD_ENV_KEEPASSXC": f"FOO,{name}"})


def test_launch_sites_apply_the_setting_and_fail_closed_on_a_refused_name(canaries, tmp_path, monkeypatch):
    from agentic_os.integrations import libreoffice_app as LO
    from agentic_os.secrets import keepassxc
    from runtime_contracts.secrets_local.store import SecretAccessError
    monkeypatch.setenv("AGENTIC_OS_CHILD_ENV_KEEPASSXC", "RDO_TEST_KP_SETTING")
    monkeypatch.setenv("RDO_TEST_KP_SETTING", "visible")
    code, out, err = keepassxc._subprocess_runner([sys.executable, "-c", DUMP], "")
    seen = json.loads(out)
    assert seen.get("RDO_TEST_KP_SETTING") == "visible"
    _assert_no_canary(seen, canaries)
    monkeypatch.setenv("AGENTIC_OS_CHILD_ENV_KEEPASSXC", "GITHUB_TOKEN")
    with pytest.raises(SecretAccessError, match="GITHUB_TOKEN"):
        keepassxc._subprocess_runner([sys.executable, "-c", DUMP], "")
    monkeypatch.setenv("AGENTIC_OS_CHILD_ENV_SOFFICE", "LD_PRELOAD")
    monkeypatch.setattr(LO.subprocess, "run", lambda *a, **k: pytest.fail("launched despite a refused setting"))
    src = tmp_path / "in.docx"
    src.write_bytes(b"x")
    with pytest.raises(LO.LibreOfficeError, match="LD_PRELOAD"):
        LO.SofficeEngine(binary="soffice").convert(str(src), "pdf", str(tmp_path / "out"))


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


# ── the guard: every launch in the covered modules passes an environment built by child_environment() ──────

COVERED = ("agentic_os/secrets/keepassxc.py", "agentic_os/integrations/libreoffice_app.py",
           "agentic_os/app_kit/capability_inventory.py")
_SUBPROCESS_LAUNCHERS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
_ASYNCIO_LAUNCHERS = {"create_subprocess_exec", "create_subprocess_shell"}


def _is_os_launcher(attr: str) -> bool:
    return attr in ("system", "popen", "startfile", "posix_spawn", "posix_spawnp", "fork", "forkpty") or \
        attr.startswith(("exec", "spawn"))


def launch_violations(source: str) -> list:
    """Every process launch in ``source`` that does not pass an environment built by ``child_environment(...)`` (directly,
    or through a name that, in the same function scope, is only ever assigned from such a call and never widened), or an
    empty ``{}``. Import aliases and from-imports of subprocess, os, asyncio, multiprocessing and pty are resolved.
    Always counted: os.system/popen/exec*/spawn*/fork and the shell-only helpers (they cannot name an environment),
    ``multiprocessing`` processes and pools and ``pty.spawn``/``pty.fork`` (the child inherits the whole environment), a
    ``child_environment(extra=...)`` that is handed the environment itself, and a helper-built name widened with
    ``.update(os.environ)``, ``|= os.environ`` or reassigned in its scope."""
    tree = ast.parse(source)
    watched = ("subprocess", "os", "asyncio", "asyncio.subprocess", "multiprocessing", "pty", "concurrent.futures")
    modules, functions = {}, {}                  # local name -> module; local name -> (module, attr)
    environ_aliases = {"environ"}                # local names bound to os.environ (`from os import environ as E`)
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name in watched:
                    modules[a.asname or a.name.split(".")[0]] = a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module in watched:
            for a in node.names:
                functions[a.asname or a.name] = (node.module.split(".")[0], a.name)
                if node.module == "os" and a.name == "environ":
                    environ_aliases.add(a.asname or a.name)

    def is_helper(expr) -> bool:
        return isinstance(expr, ast.Call) and (
            (isinstance(expr.func, ast.Name) and expr.func.id == "child_environment")
            or (isinstance(expr.func, ast.Attribute) and expr.func.attr == "child_environment"))

    def whole_environment(expr) -> bool:
        """``expr`` hands over the environment itself (os.environ / environ not read by one name)."""
        for n in ast.walk(expr):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "getattr" and len(n.args) > 1 \
                    and isinstance(n.args[1], ast.Constant) and n.args[1].value == "environ":
                return True                                  # getattr(os, "environ")
            if (isinstance(n, ast.Attribute) and n.attr == "environ") or (isinstance(n, ast.Name) and n.id in environ_aliases):
                up = parents.get(n)
                named_read = (isinstance(up, ast.Subscript) and up.value is n) or (
                    isinstance(up, ast.Attribute) and up.value is n and up.attr in ("get", "getenv"))
                if not named_read:
                    return True
        return False

    def helper_ok(expr) -> bool:
        return is_helper(expr) and not any(k.arg == "extra" and whole_environment(k.value) for k in expr.keywords)

    def scope_of(node):
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Module)):
                return node
        return tree

    def own_nodes(scope):
        """The nodes of ``scope`` that are not inside a nested function."""
        stack = list(ast.iter_child_nodes(scope))
        while stack:
            n = stack.pop()
            yield n
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                stack.extend(ast.iter_child_nodes(n))

    def name_ok(name: str, scope) -> bool:
        assigned = False
        for n in own_nodes(scope):
            if isinstance(n, (ast.Assign, ast.AnnAssign)):
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                    if n.value is None or not helper_ok(n.value):
                        return False
                    assigned = True
            elif isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name) and n.target.id == name:
                if whole_environment(n.value):
                    return False
            elif isinstance(n, ast.NamedExpr) and n.target.id == name:
                if not helper_ok(n.value):
                    return False
                assigned = True
            elif isinstance(n, (ast.For, ast.AsyncFor)) and whole_environment(n.iter) and any(
                    isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == name
                    for s in ast.walk(n) for t in (s.targets if isinstance(s, ast.Assign) else []) ):
                return False                                 # `for k in os.environ: env[k] = ...` copies it all
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension, ast.withitem)):
                bound = n.target if not isinstance(n, ast.withitem) else n.optional_vars
                if bound is not None and any(isinstance(t, ast.Name) and t.id == name for t in ast.walk(bound)):
                    return False
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("update", "setdefault") \
                    and isinstance(n.func.value, ast.Name) and n.func.value.id == name \
                    and any(whole_environment(a) for a in list(n.args) + [k.value for k in n.keywords]):
                return False
        return assigned

    out = []
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        f = call.func
        target = None
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in modules:
            target = (modules[f.value.id], f.attr)
        elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Attribute) and f.value.attr == "subprocess" \
                and isinstance(f.value.value, ast.Name) and modules.get(f.value.value.id) == "asyncio":
            target = ("asyncio", f.attr)
        elif isinstance(f, ast.Name) and f.id in functions:
            target = functions[f.id]
        elif isinstance(f, ast.Attribute) and f.attr == "ProcessPoolExecutor":
            target = ("concurrent", f.attr)
        if target is None:
            continue
        mod, attr = target
        if mod == "os" and _is_os_launcher(attr):
            out.append(f"line {call.lineno}: os.{attr} cannot be given an allowlisted environment")
            continue
        if mod == "multiprocessing" and attr in ("Process", "Pool", "get_context", "Manager"):
            out.append(f"line {call.lineno}: multiprocessing.{attr} starts children that inherit the whole environment")
            continue
        if mod == "concurrent" and attr == "ProcessPoolExecutor":
            out.append(f"line {call.lineno}: ProcessPoolExecutor starts children that inherit the whole environment")
            continue
        if mod == "pty" and attr in ("spawn", "fork"):
            out.append(f"line {call.lineno}: pty.{attr} starts a child that inherits the whole environment")
            continue
        if not ((mod == "subprocess" and attr in _SUBPROCESS_LAUNCHERS) or (mod == "asyncio" and attr in _ASYNCIO_LAUNCHERS)):
            continue
        if attr in ("getoutput", "getstatusoutput", "create_subprocess_shell"):
            out.append(f"line {call.lineno}: {mod}.{attr} runs a shell with the inherited environment")
            continue
        env = next((k.value for k in call.keywords if k.arg == "env"), None)
        ok = env is not None and (helper_ok(env) or (isinstance(env, ast.Name) and name_ok(env.id, scope_of(call)))
                                  or (isinstance(env, ast.Dict) and not env.keys))      # an empty environment passes nothing on
        if not ok:
            out.append(f"line {call.lineno}: {mod}.{attr} without env= built by child_environment()")
    return out


@pytest.mark.parametrize("rel", COVERED)
def test_every_launch_in_the_covered_modules_uses_the_allowlist(rel):
    source = (ROOT / rel).read_text(encoding="utf-8")
    assert "child_environment(" in source, rel
    assert launch_violations(source) == [], rel


@pytest.mark.parametrize("src", [
    "import subprocess, os\nsubprocess.run(['x'], env=os.environ)",
    "import subprocess, os\nsubprocess.run(['x'], env=dict(os.environ))",
    "import subprocess\nsubprocess.run(['x'], env=None)",
    "import subprocess\nsubprocess.run(['x'])",
    "from subprocess import run\nrun(['x'])",
    "from subprocess import Popen as P\nP(['x'])",
    "import subprocess as sp\nsp.run(['x'])",
    "import os\nos.system('x')",
    "import os\nos.popen('x')",
    "import os\nos.execvp('x', ['x'])",
    "from os import spawnlp\nspawnlp(0, 'x', 'x')",
    "import asyncio\nasyncio.create_subprocess_exec('x')",
    "import asyncio\nasyncio.subprocess.create_subprocess_exec('x')",
    "import asyncio\nasyncio.create_subprocess_shell('x', env=child_environment())",
    "import subprocess\nsubprocess.getoutput('x')",
    "import subprocess, os\nenv = child_environment()\nenv = dict(os.environ)\nsubprocess.run(['x'], env=env)",
])
def test_the_guard_rejects_every_inheriting_launch(src):
    """The reviewer's cases (all accepted by the first version of this guard) and a few more."""
    assert launch_violations(src), src


@pytest.mark.parametrize("src", [
    "import subprocess\nsubprocess.run(['x'], env=child_environment())",
    "import subprocess as sp\nfrom agentic_os._platform import child_env as CE\nsp.Popen(['x'], env=CE.child_environment(extra={'A': '1'}))",
    "from subprocess import run\nenv = child_environment(passthrough=('A',))\nrun(['x'], env=env)",
    "import asyncio\nasyncio.create_subprocess_exec('x', env=child_environment())",
    "import subprocess\nsubprocess.run(['x'], env={})",
])
def test_the_guard_accepts_allowlisted_launches(src):
    assert launch_violations(src) == []


@pytest.mark.skipif(not os.environ.get("PATH") or not __import__("shutil").which("keepassxc-cli"),
                    reason="keepassxc-cli not installed")
def test_real_keepassxc_cli_starts_with_the_allowlisted_environment():
    """Opt-in by presence: the real CLI starts and answers --version (no database is opened)."""
    import shutil
    out = subprocess.run([shutil.which("keepassxc-cli"), "--version"], env=child_environment(), capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0 and out.stdout.strip()
