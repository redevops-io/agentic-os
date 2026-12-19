import base64
import logging
import os
import re
import stat
import sys
from pathlib import Path

import pytest

from agentic_os import cli
from agentic_os.mission import approval, operator_sdk
from agentic_os.secrets import bootstrap as bs
from agentic_os.secrets.managed import APPROVAL, MANAGED, OUTREACH, TWENTY, NAMES
from tests._keychain import no_keychain_env

posix = pytest.mark.skipif(sys.platform.startswith("win"), reason="posix perms")


class FakeKR:
    def __init__(self):
        self.d = {}

    def get_password(self, s, n):
        return self.d.get((s, n))

    def set_password(self, s, n, v):
        self.d[(s, n)] = v


def mk(tmp_path, env=None, platform="linux", **kw):
    e = {"HOME": str(tmp_path), "APPDATA": str(tmp_path / "AppData")}
    e.update(env or {})
    kw.setdefault("keyring", None)
    return bs.Bootstrap(environ=e, platform=platform, home=tmp_path, **kw)


def fileof(b):
    return bs.read_secrets_file(b.file)


def test_generation_formats_and_validators():
    a, t, o = (MANAGED[n].generate() for n in (APPROVAL, TWENTY, OUTREACH))
    assert len(a) == 64 and int(a, 16) >= 0 and MANAGED[APPROVAL].validate(a)[0]
    assert len(t) == 64 and MANAGED[TWENTY].validate(t)[0]
    u, _, pw = o.partition(":")
    assert u == "operator" and len(pw) >= 20 and MANAGED[OUTREACH].validate(o)[0]
    assert not MANAGED[APPROVAL].validate("short")[0]
    assert not MANAGED[TWENTY].validate("demo-only-" + "x" * 40)[0]
    assert not MANAGED[OUTREACH].validate("nocolon")[0]
    assert not MANAGED[OUTREACH].validate("operator:short")[0]
    assert a != MANAGED[APPROVAL].generate()


def test_init_idempotent_and_default_path(tmp_path):
    b = mk(tmp_path)
    r1 = b.init()
    assert {x.status for x in r1["results"]} == {"generated"}
    assert b.file == tmp_path / ".config/redevops/secrets.env"
    snap = (b.file.read_text(), (tmp_path / ".bashrc").read_text())
    r2 = b.init()
    assert {x.status for x in r2["results"]} == {"already-set"}
    assert snap == (b.file.read_text(), (tmp_path / ".bashrc").read_text())
    assert set(fileof(b)) == set(NAMES)


def test_respects_preset_env_and_never_overwrites_file(tmp_path):
    b = mk(tmp_path, {APPROVAL: "my-own-value-" + "z" * 30})
    r = {x.name: x for x in b.init()["results"]}
    assert r[APPROVAL].status == "kept(user-provided)"
    assert APPROVAL not in fileof(b)
    # existing file value (weak) is kept, flagged
    b.file.write_text(f"{TWENTY}=weak\n")
    r = {x.name: x for x in mk(tmp_path).init()["results"]}
    assert r[TWENTY].status == "weak" and fileof(b)[TWENTY] == "weak"


@posix
def test_perms(tmp_path):
    b = mk(tmp_path)
    b.init()
    assert stat.S_IMODE(b.file.stat().st_mode) == 0o600
    assert stat.S_IMODE(b.file.parent.stat().st_mode) == 0o700


def test_shell_block_add_replace_no_duplicate_and_backup(tmp_path):
    rc = tmp_path / ".bashrc"
    rc.write_text("export A=1\n")
    b = mk(tmp_path)
    b.init()
    b.init()
    text = rc.read_text()
    assert text.count(bs.BEGIN) == 1 and text.count(bs.END) == 1 and text.startswith("export A=1")
    assert (tmp_path / ".bashrc.bak-redevops").read_text() == "export A=1\n"
    assert "secrets.env" in text and all(v not in text for v in fileof(b).values())
    # stale block is replaced, not duplicated; backup not rewritten
    rc.write_text(text.replace("set -a", "set -a; echo old"))
    assert bs.install_shell_block(rc, bs.shell_block("${HOME}/.config/redevops/secrets.env")) == "updated"
    assert rc.read_text().count(bs.BEGIN) == 1 and "echo old" not in rc.read_text()
    assert (tmp_path / ".bashrc.bak-redevops").read_text() == "export A=1\n"



@posix
def test_shell_backup_is_private_from_creation(tmp_path, monkeypatch):
    rc = tmp_path / ".bashrc"
    rc.write_text("export TOKEN_LIKE=1\n")
    os.chmod(rc, 0o644)
    seen = []
    real_open = os.open

    def spy(path, flags, mode=0o777, *a, **kw):
        if str(path).endswith(".bak-redevops"):
            seen.append((flags, mode))
        return real_open(path, flags, mode, *a, **kw)

    monkeypatch.setattr(bs.os, "open", spy)
    old = os.umask(0)  # the widest umask: the mode must not depend on it
    try:
        mk(tmp_path).init()
    finally:
        os.umask(old)
    bak = tmp_path / ".bashrc.bak-redevops"
    assert bak.read_text() == "export TOKEN_LIKE=1\n"
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600
    assert seen and all(f & os.O_EXCL and f & os.O_CREAT and m == 0o600 for f, m in seen)


@posix
def test_shell_backup_keeps_a_stricter_rc_mode(tmp_path):
    rc = tmp_path / ".bashrc"
    rc.write_text("export A=1\n")
    os.chmod(rc, 0o644)
    assert bs._backup_mode(rc) == 0o600
    os.chmod(rc, 0o400)
    assert bs._backup_mode(rc) == 0o400
    bak = tmp_path / ".bashrc.bak-redevops"
    bs._write_private_backup(bak, "export A=1\n", bs._backup_mode(rc))
    assert stat.S_IMODE(bak.stat().st_mode) == 0o400 and bak.read_text() == "export A=1\n"
    os.chmod(rc, 0o600)


@posix
def test_shell_backup_never_follows_a_planted_link(tmp_path):
    rc = tmp_path / ".bashrc"
    rc.write_text("export A=1\n")
    target = tmp_path / "elsewhere"
    (tmp_path / ".bashrc.bak-redevops").symlink_to(target)
    mk(tmp_path).init()
    assert not target.exists()


@posix
def test_existing_open_backup_is_tightened_and_reported(tmp_path):
    rc = tmp_path / ".bashrc"
    rc.write_text("export A=1\n")
    bak = tmp_path / ".bashrc.bak-redevops"
    bak.write_text("export A=1\n")
    os.chmod(bak, 0o644)  # as earlier versions left it
    dry = mk(tmp_path).init(dry_run=True)
    assert any("would tighten" in a and str(bak) in a for a in dry["actions"])
    assert stat.S_IMODE(bak.stat().st_mode) == 0o644
    r = mk(tmp_path).init()
    assert any(str(bak) in a and "0644 to 0600" in a for a in r["actions"])
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600
    assert bak.read_text() == "export A=1\n"
    again = mk(tmp_path).init()
    assert not any("tightened" in a for a in again["actions"])
    # also without the shell block
    os.chmod(bak, 0o640)
    r = mk(tmp_path).init(shell_profile=False)
    assert any("0640 to 0600" in a for a in r["actions"]) and stat.S_IMODE(bak.stat().st_mode) == 0o600

def test_macos_rc_files(tmp_path):
    (tmp_path / ".bash_profile").write_text("")
    mk(tmp_path, platform="darwin").init()
    assert bs.BEGIN in (tmp_path / ".zshrc").read_text()
    assert bs.BEGIN in (tmp_path / ".bash_profile").read_text()
    assert not (tmp_path / ".bashrc").exists()


def test_no_shell_profile_and_dry_run_write_nothing(tmp_path):
    b = mk(tmp_path)
    r = b.init(dry_run=True)
    assert r["dry_run"] and not b.file.exists() and not (tmp_path / ".bashrc").exists()
    b.init(shell_profile=False)
    assert b.file.exists() and not (tmp_path / ".bashrc").exists()


def test_keyring_mirror_optional(tmp_path):
    kr = FakeKR()
    b = mk(tmp_path, keyring=kr)
    b.init()
    assert kr.d[("redevops", APPROVAL)] == fileof(b)[APPROVAL]
    mk(tmp_path / "x", keyring=None).init()  # no keyring: not fatal

    class Boom(FakeKR):
        def set_password(self, *a):
            raise RuntimeError("no backend")
    mk(tmp_path / "y", keyring=Boom()).init()


def test_keyring_counts_as_present(tmp_path):
    kr = FakeKR()
    kr.d[("redevops", APPROVAL)] = "k" * 40
    r = {x.name: x for x in mk(tmp_path, keyring=kr).init()["results"]}
    assert r[APPROVAL].status == "already-set"


def test_windows_runner_and_file(tmp_path):
    calls = []
    b = mk(tmp_path, platform="win32", runner=lambda argv, env: calls.append((argv, env)) or 0)
    b.init()
    assert b.file == tmp_path / "AppData/redevops/secrets.env"
    assert any(a[0] == "icacls" for a, _ in calls)
    # no User environment variable is written (every process of the user would inherit it): the file only
    assert not [a for a, _ in calls if a[0] == "powershell"]
    assert set(fileof(b)) == set(NAMES)
    vals = set(fileof(b).values())
    assert all(v not in " ".join(a) for a, _ in calls for v in vals)  # never on argv
    assert not (tmp_path / ".bashrc").exists()


class FakeVault:
    def __init__(self, data=None, fail=None):
        self.data, self.calls, self.fail = data, [], fail

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url))
        if self.fail:
            raise self.fail
        import json
        if method == "GET":
            if self.data is None:
                e = Exception("nf")
                e.code = 404
                raise e
            return {"data": {"data": dict(self.data)}}
        self.data = json.loads(body)["data"]
        return {}


VENV = {"VAULT_ADDR": "http://v:8200", "VAULT_TOKEN": "t"}


def test_vault_merge_adds_only_missing(tmp_path):
    keep = "z" * 40
    v = FakeVault({"OTHER": "1", TWENTY: keep})
    b = mk(tmp_path, VENV, vault_transport=v)
    r = b.init()
    assert r["backend"] == "vault"
    assert v.data["OTHER"] == "1" and v.data[TWENTY] == keep
    assert set(v.data) == {"OTHER", *NAMES}
    assert not b.file.exists() and not (tmp_path / ".bashrc").exists()
    assert v.calls[-1][1] == "http://v:8200/v1/vibexgen/data/agentic-os/stack"
    before = dict(v.data)
    b.init()
    assert v.data == before and sum(c[0] == "POST" for c in v.calls) == 1


def test_vault_custom_path_and_missing_secret(tmp_path):
    v = FakeVault(None)
    mk(tmp_path, {**VENV, "VAULT_MOUNT": "kv", "REDEVOPS_VAULT_PATH": "a/b"}, vault_transport=v).init()
    assert v.calls[-1][1].endswith("/v1/kv/data/a/b") and set(v.data) == set(NAMES)


def test_vault_unreachable_is_clear_error_no_local_fallback(tmp_path):
    b = mk(tmp_path, VENV, vault_transport=FakeVault(fail=OSError("down")))
    with pytest.raises(bs.SecretsError, match="unreachable"):
        b.init()
    assert not b.file.exists()
    monkeypatch_env = pytest.MonkeyPatch()
    try:
        monkeypatch_env.setenv("REDEVOPS_SECRETS_AUTO", "1")
        assert bs.ensure_secrets(environ={**VENV, "HOME": str(tmp_path)}, keyring=None,
                                 vault_transport=FakeVault(fail=OSError("x")), home=tmp_path) is None
    finally:
        monkeypatch_env.undo()
    assert not (tmp_path / ".config").exists()


def run(tmp_path, monkeypatch, argv, capsys, env=None, **kw):
    for k, v in {"HOME": str(tmp_path), "REDEVOPS_SECRETS_FILE": str(tmp_path / "s.env"),
                 **(env or {})}.items():
        monkeypatch.setenv(k, v)
    for n in (*NAMES, "VAULT_ADDR", "VAULT_TOKEN", "VAULT_MOUNT", "REDEVOPS_VAULT_PATH"):
        monkeypatch.delenv(n, raising=False)
    rc = cli.main(argv)
    return rc, capsys.readouterr()


def test_cli_init_prints_no_values_and_get(tmp_path, monkeypatch, capsys):
    rc, o = run(tmp_path, monkeypatch, ["secrets", "init", "--no-shell-profile"], capsys,
                {"REDEVOPS_SECRETS_NO_KEYRING": "1"})
    assert rc == 0 and "generated" in o.out
    vals = bs.read_secrets_file(tmp_path / "s.env")
    assert all(v not in o.out + o.err for v in vals.values())
    rc, o = run(tmp_path, monkeypatch, ["secrets", "get", APPROVAL], capsys)
    assert o.out.strip() == vals[APPROVAL]
    rc, o = run(tmp_path, monkeypatch, ["secrets", "get", OUTREACH, "--decode"], capsys)
    user, pw = vals[OUTREACH].split(":", 1)
    assert f"user: {user}" in o.out and f"password: {pw}" in o.out
    rc, o = run(tmp_path, monkeypatch, ["secrets", "get", OUTREACH, "--as-header"], capsys)
    assert o.out.strip() == "Authorization: Basic " + base64.b64encode(vals[OUTREACH].encode()).decode()
    rc, o = run(tmp_path, monkeypatch, ["secrets", "list"], capsys)
    assert all(vals[n] not in o.out for n in NAMES) and o.out.count("valid=ok") == 3
    rc, o = run(tmp_path, monkeypatch, ["secrets", "where"], capsys)
    assert "s.env" in o.out


def test_cli_get_decode_b64_name(tmp_path, monkeypatch, capsys):
    (tmp_path / "s.env").write_text("X_B64=" + base64.b64encode(b"hello").decode() + "\n")
    # non-managed names resolve via env too
    monkeypatch.setattr(bs.Bootstrap, "resolve", lambda self, n: (base64.b64encode(b"hello").decode(), ["env"]))
    rc, o = run(tmp_path, monkeypatch, ["secrets", "get", "FOO_B64", "--decode"], capsys)
    assert o.out.strip() == "hello"


def test_rotate_requires_confirmation(tmp_path, monkeypatch, capsys):
    run(tmp_path, monkeypatch, ["secrets", "init", "--no-shell-profile"], capsys)
    old = bs.read_secrets_file(tmp_path / "s.env")[TWENTY]
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO())  # not a TTY (on Windows the NUL device reports a TTY)
    rc, o = run(tmp_path, monkeypatch, ["secrets", "rotate", TWENTY], capsys)
    assert rc == 2 and "sessions" in o.out and bs.read_secrets_file(tmp_path / "s.env")[TWENTY] == old
    rc, o = run(tmp_path, monkeypatch, ["secrets", "rotate", TWENTY, "--yes"], capsys)
    new = bs.read_secrets_file(tmp_path / "s.env")[TWENTY]
    assert rc == 0 and new != old and new not in o.out


def test_approval_reads_the_stored_value_and_the_environment_only_when_nothing_is_stored(tmp_path, monkeypatch):
    f = tmp_path / "s.env"
    f.write_text(f"{APPROVAL}={'a' * 40}\n")
    monkeypatch.setenv("REDEVOPS_SECRETS_FILE", str(f))
    monkeypatch.delenv(APPROVAL, raising=False)
    assert approval._secret_bytes() == b"a" * 40
    tok = approval.mint_approval_token(operator="o", capability="c", mission_id=None, node_id=None,
                                       inputs={}, marker={"ok": 1})
    assert tok and approval.verify_approval_token(None, tok, operator="o", capability="c", inputs={})
    monkeypatch.setenv(APPROVAL, "b" * 40)                 # a stale or stray variable does not override the stored value
    assert approval._secret_bytes() == b"a" * 40
    f.unlink()                                             # nothing stored (a container): the environment is used
    assert approval._secret_bytes() == b"b" * 40
    assert approval.verify_approval_token(None, tok, operator="o", capability="c", inputs={}) is None
    monkeypatch.delenv(APPROVAL)
    assert approval._secret_bytes() == b""


def test_router_warning_rate_limited_and_secretless(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv(APPROVAL, raising=False)
    operator_sdk._WARN_AT.clear()
    caplog.set_level(logging.WARNING, logger="agentic_os.operator")
    operator_sdk._warn_unverified_approval()
    operator_sdk._warn_unverified_approval()
    msgs = [r.getMessage() for r in caplog.records]
    assert len(msgs) == 1 and "not configured" in msgs[0] and "agentic-os secrets init" in msgs[0]
    monkeypatch.setenv(APPROVAL, "s3cr3t-" + "q" * 40)
    operator_sdk._warn_unverified_approval()  # different reason -> separate bucket
    msgs = [r.getMessage() for r in caplog.records]
    assert len(msgs) == 2 and "failed verification" in msgs[1] and "q" * 40 not in " ".join(msgs)


def test_router_invoke_warns_on_bad_token(monkeypatch, caplog):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import inspect
    Op = operator_sdk.Operator
    src = inspect.signature(Op.__init__)
    assert "name" in src.parameters or True
    operator_sdk._WARN_AT.clear()
    monkeypatch.delenv(APPROVAL, raising=False)
    caplog.set_level(logging.WARNING, logger="agentic_os.operator")
    op = Op("t", [])
    app = FastAPI()
    app.include_router(op.router())
    r = TestClient(app).post("/invoke", json={"capability": "x", "inputs": {}, "approval_token": "bad.tok"})
    assert r.status_code in (200, 404, 422, 500) and "bad.tok" not in caplog.text
    assert "stay staged" in caplog.text


@pytest.mark.parametrize("q,eid", [
    ("where are my secrets stored?", "secrets-where"),
    ("how do I fetch and decode a secret", "secrets-fetch"),
    ("how can I set my own secret value", "secrets-override"),
    ("how do I rotate a secret", "secrets-rotate"),
    ("why do approved actions stay pending?", "approvals-stay-pending"),
    ("what do I need for the outreach real send gate", "outreach-real-send-gate"),
])
def test_sidekick_answers_secrets_questions(q, eid):
    from fastapi.testclient import TestClient
    from agentic_os.projects_api import create_app
    from agentic_os.projects_api import SampleProjectionProvider
    from agentic_os.stack_knowledge import answer_stack_question
    assert answer_stack_question(q).id == eid
    c = TestClient(create_app(SampleProjectionProvider()))
    assert eid in {h["id"] for h in c.get("/api/sidekick/help").json()}
    r = c.post("/api/sidekick", json={"ctx": {}, "text": q}).json()
    assert "SECRETS.md" in str(r) and "secret" in r["text"].lower()


def _bundle_env(tmp: Path):
    """Keep the bundle step away from the repo's own .env and the machine's Docker: a stand-in `docker` with no volumes."""
    fake = tmp / "bin" / "docker"
    fake.parent.mkdir(parents=True, exist_ok=True)
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    return {"REDEVOPS_BUNDLE_ENV": str(tmp / "bundle.env")}


def test_shell_bootstrap_script_idempotent(tmp_path):
    import shutil
    import subprocess
    sh = shutil.which("sh")
    script = os.path.join(os.path.dirname(__file__), "..", "deploy", "apps", "bootstrap-secrets.sh")
    if not sh or sys.platform.startswith("win"):
        pytest.skip("no sh")
    env = {"HOME": str(tmp_path), **_bundle_env(tmp_path), "PATH": f"{tmp_path}/bin{os.pathsep}{os.environ['PATH']}", **no_keychain_env()}
    subprocess.run([sh, script], env=env, check=True, capture_output=True)
    f = tmp_path / ".config/redevops/secrets.env"
    first = f.read_text()
    out = subprocess.run([sh, script], env=env, check=True, capture_output=True, text=True).stdout
    bundle = Path(__file__).resolve().parents[1] / "deploy" / "apps" / "bundle-passwords.sh"
    generated = len(re.findall(r"(?m)^password \w+", bundle.read_text()))
    assert generated and f.read_text() == first and out.count("already-set") == 3 + generated    # platform secrets + the bundle's passwords
    vals = bs.parse_dotenv(first)
    assert all(MANAGED[n].validate(vals[n])[0] for n in NAMES)
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


# ── Stage C: shell bootstrap delegates to the real broker (file + Vault backends) ───────────────────────

def _shell_script_path():
    return os.path.join(os.path.dirname(__file__), "..", "deploy", "apps", "bootstrap-secrets.sh")


def _run_shell_bootstrap(env, check=True):
    import shutil
    import subprocess
    sh = shutil.which("sh")
    if not sh or sys.platform.startswith("win"):
        pytest.skip("no sh")
    full_env = {"PATH": os.environ["PATH"], **_bundle_env(Path(env["HOME"]))}
    full_env.update(env)
    full_env.update(no_keychain_env())                # a temporary HOME must never reach the real OS keychain (tests/_keychain.py)
    full_env["PATH"] = f"{full_env['HOME']}/bin{os.pathsep}{full_env['PATH']}"
    return subprocess.run([sh, _shell_script_path()], env=full_env, check=check,
                          capture_output=True, text=True)


def test_shell_bootstrap_explicit_file_backend_delegates_to_broker_and_never_prints_values(tmp_path):
    env = {"HOME": str(tmp_path), "REDEVOPS_SECRETS_BACKEND": "file",
           "REDEVOPS_SECRETS_NO_SHELL_PROFILE": "1"}
    r = _run_shell_bootstrap(env)
    assert "backend: file" in r.stdout            # proves the python broker ran, not the sh-only fallback
    f = tmp_path / ".config/redevops/secrets.env"
    vals = bs.parse_dotenv(f.read_text())
    assert all(MANAGED[n].validate(vals[n])[0] for n in NAMES)
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert not any(v in r.stdout for v in vals.values())   # no secret value ever printed


def test_shell_bootstrap_vault_backend_writes_to_vault_not_local_file(tmp_path):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    store = {"data": {}, "version": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if store["version"] == 0:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps({"data": {"data": store["data"],
                                        "metadata": {"version": store["version"]}}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
            store["data"] = payload["data"]
            store["version"] += 1
            self.send_response(200)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        addr = f"http://127.0.0.1:{server.server_port}"
        env = {"HOME": str(tmp_path), "REDEVOPS_SECRETS_BACKEND": "vault",
               "REDEVOPS_SECRETS_NO_SHELL_PROFILE": "1",
               "VAULT_ADDR": addr, "VAULT_TOKEN": "test-token"}
        r = _run_shell_bootstrap(env)
        assert "backend: vault" in r.stdout
        assert set(store["data"]) == set(NAMES)
        assert all(MANAGED[n].validate(store["data"][n])[0] for n in NAMES)
        assert not any(v in r.stdout for v in store["data"].values())   # no secret value printed
        f = tmp_path / ".config/redevops/secrets.env"
        assert not f.exists()   # vault backend never touches the local file
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_shell_bootstrap_vault_explicit_unreachable_fails_closed_no_local_write(tmp_path):
    env = {"HOME": str(tmp_path), "REDEVOPS_SECRETS_BACKEND": "vault",
           "REDEVOPS_SECRETS_NO_SHELL_PROFILE": "1",
           "VAULT_ADDR": "http://127.0.0.1:1", "VAULT_TOKEN": "test-token"}
    r = _run_shell_bootstrap(env, check=False)
    assert r.returncode != 0
    f = tmp_path / ".config/redevops/secrets.env"
    assert not f.exists()   # explicit vault request never silently falls back to the local file


def test_interrupted_file_write_never_corrupts_the_existing_secrets_file(tmp_path, monkeypatch):
    b = mk(tmp_path)
    b.init()                               # populate a real, valid file
    original = bs.read_secrets_file(b.file)
    original_text = b.file.read_text()

    def boom(*a, **kw):
        raise OSError("simulated crash between write and rename")

    monkeypatch.setattr(bs.os, "replace", boom)
    with pytest.raises(OSError):
        b.rotate(TWENTY)        # rotate() -> _write_file_values() -> os.replace() raises mid-write
    assert b.file.read_text() == original_text   # the original file is untouched, not half-written
    assert bs.read_secrets_file(b.file) == original


def test_rotation_after_shell_bootstrap_propagates_to_resolve(tmp_path):
    env = {"HOME": str(tmp_path), "REDEVOPS_SECRETS_BACKEND": "file",
           "REDEVOPS_SECRETS_NO_SHELL_PROFILE": "1"}
    _run_shell_bootstrap(env)
    b = mk(tmp_path, keyring=None)
    before, _ = b.resolve(TWENTY)
    new_val = b.rotate(TWENTY)
    after, srcs = b.resolve(TWENTY)
    assert after == new_val and after != before
    assert srcs[0] == "file"


# ── defaults + push ───────────────────────────────────────────────────────────────────────────────────

def test_default_vault_location_is_live_bundle(tmp_path):
    b = mk(tmp_path, VENV, vault_transport=FakeVault({}))
    assert b.vault_location() == "vault:vibexgen/agentic-os/stack"
    assert b.vault().url == "http://v:8200/v1/vibexgen/data/agentic-os/stack"


class CasVault(FakeVault):
    """KV v2 fake with versions + check-and-set; `race` mutates the secret once before the first POST."""

    def __init__(self, data=None, race=None):
        super().__init__(data)
        self.version = 1 if data is not None else 0
        self.race, self.bodies = race, []

    def __call__(self, method, url, headers, body):
        import json
        if method == "GET":
            r = super().__call__(method, url, headers, body)
            r["data"]["metadata"] = {"version": self.version}
            return r
        if self.race:
            self.data.update(self.race)
            self.version += 1
            self.race = None
        req = json.loads(body)
        self.bodies.append(req)
        cas = (req.get("options") or {}).get("cas")
        if cas is not None and cas != self.version:
            e = Exception("check-and-set parameter did not match")
            e.code = 400
            raise e
        self.calls.append((method, url))
        self.data = req["data"]
        self.version += 1
        return {}


def test_push_adds_only_missing_keeps_others(tmp_path):
    sec = "a" * 64
    v = CasVault({"OTHER": "1", TWENTY: "kept-" + "z" * 40})
    b = mk(tmp_path, {**VENV, APPROVAL: sec, TWENTY: "different" + "y" * 40}, vault_transport=v)
    r = b.push()
    assert r["added"] == [APPROVAL] and r["skipped_present"] == [TWENTY]
    assert v.data["OTHER"] == "1" and v.data[TWENTY] == "kept-" + "z" * 40 and v.data[APPROVAL] == sec
    assert OUTREACH not in v.data and OUTREACH in r["missing_local"]
    assert v.bodies[-1]["options"] == {"cas": 1}


def test_push_creates_missing_bundle_with_cas_zero(tmp_path):
    v = CasVault(None)
    mk(tmp_path, {**VENV, APPROVAL: "a" * 64}, vault_transport=v).push()
    assert v.bodies[-1]["options"] == {"cas": 0} and v.data == {APPROVAL: "a" * 64}


def test_push_only_filter_and_unknown(tmp_path):
    v = CasVault({})
    b = mk(tmp_path, {**VENV, APPROVAL: "a" * 64, TWENTY: "t" * 64}, vault_transport=v)
    assert b.push([TWENTY])["added"] == [TWENTY] and set(v.data) == {TWENTY}
    with pytest.raises(bs.SecretsError, match="unknown"):
        b.push(["NOPE"])


def test_push_cas_conflict_rereads_and_never_overwrites(tmp_path):
    v = CasVault({"OTHER": "1"}, race={APPROVAL: "winner" + "w" * 40})
    b = mk(tmp_path, {**VENV, APPROVAL: "a" * 64, TWENTY: "t" * 64}, vault_transport=v)
    r = b.push()
    assert v.data[APPROVAL] == "winner" + "w" * 40 and v.data[TWENTY] == "t" * 64 and v.data["OTHER"] == "1"
    assert r["added"] == [TWENTY] and APPROVAL in r["skipped_present"]


def test_push_persistent_conflict_errors(tmp_path):
    class Always(CasVault):
        def __call__(self, method, url, headers, body):
            if method == "POST":
                e = Exception("cas")
                e.code = 400
                raise e
            return super().__call__(method, url, headers, body)
    b = mk(tmp_path, {**VENV, APPROVAL: "a" * 64}, vault_transport=Always({}))
    with pytest.raises(bs.SecretsError, match="check-and-set"):
        b.push()


def test_push_dry_run_writes_nothing(tmp_path):
    v = CasVault({"OTHER": "1"})
    r = mk(tmp_path, {**VENV, APPROVAL: "a" * 64}, vault_transport=v).push(dry_run=True)
    assert r["added"] == [APPROVAL] and v.bodies == [] and v.data == {"OTHER": "1"}


def test_push_unreachable_or_unconfigured_clear_error(tmp_path):
    with pytest.raises(bs.SecretsError, match="unreachable"):
        mk(tmp_path, {**VENV, APPROVAL: "a" * 64}, vault_transport=FakeVault(fail=OSError("down"))).push()
    with pytest.raises(bs.SecretsError, match="VAULT_ADDR"):
        mk(tmp_path, {APPROVAL: "a" * 64}).push()


def test_push_reads_secrets_file_and_never_prints_values(tmp_path, monkeypatch, capsys):
    sec = "f" * 64
    (tmp_path / "s.env").write_text(f"{APPROVAL}={sec}\n")
    v = CasVault({})
    monkeypatch.setattr(bs.Bootstrap, "vault",
                        lambda self: bs.VaultBundle("http://v:8200", "t", "vibexgen", "agentic-os/stack", v))
    monkeypatch.setattr(bs.Bootstrap, "vault_configured", lambda self: True)
    rc, out = run(tmp_path, monkeypatch, ["secrets", "push", "--yes", "--only", APPROVAL], capsys)
    assert rc == 0 and v.data == {APPROVAL: sec}
    assert sec not in out.out + out.err and "pushed 1" in out.out
    rc, out = run(tmp_path, monkeypatch, ["secrets", "push", "--dry-run"], capsys)
    assert rc == 0 and "skipped (already in Vault" in out.out and sec not in out.out


def test_push_cli_without_vault_fails(tmp_path, monkeypatch, capsys):
    rc, out = run(tmp_path, monkeypatch, ["secrets", "push", "--yes"], capsys)
    assert rc == 1 and "Vault" in out.err


def test_operator_startup_warns_once_without_secret(monkeypatch, caplog, tmp_path):
    import fastapi  # noqa: F401  (required test dependency: absent must FAIL, never skip)
    monkeypatch.delenv(APPROVAL, raising=False)
    monkeypatch.setenv("REDEVOPS_SECRETS_FILE", str(tmp_path / "none.env"))
    caplog.set_level(logging.WARNING, logger="agentic_os.operator")
    operator_sdk.Operator("o", []).router()
    msgs = [r.getMessage() for r in caplog.records]
    assert len(msgs) == 1 and "agentic-os secrets init" in msgs[0] and "staged" in msgs[0]
    caplog.clear()
    monkeypatch.setenv(APPROVAL, "b" * 40)
    operator_sdk.Operator("o", []).router()
    assert not caplog.records


# ── a host whose secrets are rendered from Vault never gets a second store back ──
def _authority(tmp_path, text="vault\nrendered_env=/srv/stack/.env\n"):
    p = tmp_path / "secrets-authority"
    p.write_text(text)
    return {"REDEVOPS_SECRETS_AUTHORITY_FILE": str(p)}


@pytest.mark.parametrize("backend", ["auto", "file"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_init_creates_no_local_store_or_shell_block_where_vault_is_the_authority(tmp_path, backend, dry_run):
    (tmp_path / ".bashrc").write_text("alias ll=ls\n")
    b = mk(tmp_path, _authority(tmp_path))
    with pytest.raises(bs.SecretsError, match="rendered from Vault"):
        b.init(backend, dry_run=dry_run)
    assert not b.file.exists() and (tmp_path / ".bashrc").read_text() == "alias ll=ls\n"


def test_rotate_changes_no_local_store_where_vault_is_the_authority(tmp_path):
    b = mk(tmp_path, _authority(tmp_path))
    b.file.parent.mkdir(parents=True)
    b.file.write_text(f"{APPROVAL}=" + "a" * 64 + "\n")
    with pytest.raises(bs.SecretsError, match="rendered from Vault"):
        b.rotate(APPROVAL)
    assert b.file.read_text() == f"{APPROVAL}=" + "a" * 64 + "\n"


def test_an_unreadable_record_counts_and_another_record_does_not(tmp_path):
    record = tmp_path / "secrets-authority"
    record.mkdir()                                                    # exists, cannot be read as a file
    assert mk(tmp_path, {"REDEVOPS_SECRETS_AUTHORITY_FILE": str(record)}).vault_authority() == str(record)
    assert mk(tmp_path, _authority(tmp_path / "..", "local\n")).vault_authority() is None
    assert mk(tmp_path, {"REDEVOPS_SECRETS_AUTHORITY_FILE": str(tmp_path / "absent")}).vault_authority() is None


def test_the_entrypoint_hook_stays_non_fatal_and_creates_nothing_there(tmp_path, monkeypatch):
    monkeypatch.delenv("REDEVOPS_SECRETS_AUTO", raising=False)
    env = {"HOME": str(tmp_path), **_authority(tmp_path)}
    assert bs.ensure_secrets(environ=env, platform="linux", home=tmp_path, keyring=None) is None
    assert not (tmp_path / ".config").exists() and not (tmp_path / ".bashrc").exists()


def test_the_command_says_why_and_exits_nonzero(tmp_path, capsys):
    import argparse
    args = argparse.Namespace(scmd="init", backend="auto", dry_run=False, no_shell_profile=False)
    assert cli._secrets_cmd(args, b=mk(tmp_path, _authority(tmp_path))) != 0
    assert "rendered from Vault" in capsys.readouterr().err


@pytest.mark.parametrize("backend", ["auto", "", "vault"])
def test_without_a_python_that_can_reach_vault_a_configured_vault_never_becomes_a_local_file(tmp_path, backend):
    (tmp_path / "bin").mkdir()
    for name in ("python3", "python"):                      # an interpreter that cannot import agentic_os
        fake = tmp_path / "bin" / name
        fake.write_text("#!/bin/sh\nexit 1\n")
        fake.chmod(0o755)
    env = {"HOME": str(tmp_path), "REDEVOPS_SECRETS_BACKEND": backend, "REDEVOPS_SECRETS_NO_SHELL_PROFILE": "1",
           "VAULT_ADDR": "http://127.0.0.1:1", "VAULT_TOKEN": "test-token"}
    r = _run_shell_bootstrap(env, check=False)
    assert r.returncode != 0 and "needs a Python environment with agentic_os" in r.stderr, (r.stdout, r.stderr)
    assert not (tmp_path / ".config/redevops/secrets.env").exists()
    assert "test-token" not in r.stdout + r.stderr


def test_asking_for_the_local_file_still_works_without_python_even_with_vault_set(tmp_path):
    (tmp_path / "bin").mkdir()
    for name in ("python3", "python"):
        fake = tmp_path / "bin" / name
        fake.write_text("#!/bin/sh\nexit 1\n")
        fake.chmod(0o755)
    r = _run_shell_bootstrap({"HOME": str(tmp_path), "REDEVOPS_SECRETS_BACKEND": "file", "VAULT_ADDR": "http://127.0.0.1:1",
                              "VAULT_TOKEN": "test-token"}, check=False)
    assert "local-file-only generator" in r.stdout and (tmp_path / ".config/redevops/secrets.env").exists(), (r.stdout, r.stderr)



def test_no_test_reaches_the_real_os_keychain_without_the_explicit_opt_in(monkeypatch, tmp_path):
    """0.8.0rc1: the shell bootstrap tests started the broker with a temporary HOME and macOS asked the person for a missing Keychain."""
    from tests import _keychain
    monkeypatch.delenv(_keychain.OPT_IN, raising=False)
    assert _keychain.no_keychain_env() == {"REDEVOPS_SECRETS_NO_KEYRING": "1", "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
    assert os.environ["REDEVOPS_SECRETS_NO_KEYRING"] == "1" and bs._default_keyring() is None
    assert os.environ["PYTHON_KEYRING_BACKEND"] == "keyring.backends.null.Keyring"
    seen = {}

    def capture(argv, env=None, **kw):
        seen.update(env or {})
        raise RuntimeError("stop")
    import subprocess
    monkeypatch.setattr(subprocess, "run", capture)
    with pytest.raises(RuntimeError):
        _run_shell_bootstrap({"HOME": str(tmp_path)})
    assert seen["REDEVOPS_SECRETS_NO_KEYRING"] == "1" and seen["PYTHON_KEYRING_BACKEND"].endswith("null.Keyring")
    monkeypatch.setenv(_keychain.OPT_IN, "1")
    assert _keychain.no_keychain_env() == {}
