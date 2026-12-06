"""An app's ``.env`` is read without exporting its credentials (agentic_os.app_kit.app_env).

Each app module is imported with a synthetic ``.env`` (canary values, never a real file: the read is replaced): the
app's own code holds each credential, ``os.environ`` holds none of them, and a child that inherits the whole environment
sees none of them. Configuration names in the same file still reach ``os.environ`` as before. A guard keeps the apps'
modules from reading a credential name from ``os.environ`` directly again."""
from __future__ import annotations

import ast
import importlib
import json
import logging
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_os._platform.child_env import looks_like_credential
from agentic_os.app_kit import app_env

ROOT = Path(__file__).resolve().parents[1]
APPS = ROOT / "apps"
DUMP = "import json, os, sys; sys.stdout.write(json.dumps(dict(os.environ)))"

#: app -> (module, {attribute: credential name}) the module reads from its .env
CASES = {
    "billing": ("core", {"LAGO_API_KEY": "LAGO_API_KEY"}),
    "books": ("core", {"ERPNEXT_API_KEY": "ERPNEXT_API_KEY", "ERPNEXT_API_SECRET": "ERPNEXT_API_SECRET"}),
    "agentic-crm": ("core", {"ERPNEXT_API_KEY": "ERPNEXT_API_KEY", "ERPNEXT_API_SECRET": "ERPNEXT_API_SECRET"}),
    "agentic-privacy": ("core", {"LAGO_KEY": "LAGO_API_KEY", "SMTP_PASS": "SMTP_PASS"}),
    "control-tower": ("core", {"METABASE_SESSION": "METABASE_SESSION", "METABASE_ADMIN_PASSWORD": "METABASE_ADMIN_PASSWORD"}),
    "edge-sentinel": ("core", {"CROWDSEC_BOUNCER_KEY": "CROWDSEC_BOUNCER_KEY",
                               "CROWDSEC_MACHINE_PASSWORD": "CROWDSEC_MACHINE_PASSWORD"}),
    "growth-assistant": ("core", {"LISTMONK_API_TOKEN": "LISTMONK_API_TOKEN", "POSTIZ_API_KEY": "POSTIZ_API_KEY"}),
    "growth-engine": ("core", {"ADMIN_PASS": "UMAMI_ADMIN_PASS"}),
    "lifecycle": ("core", {"LISTMONK_API_TOKEN": "LISTMONK_API_TOKEN"}),
    "market-radar": ("core", {"CD_API_KEY": "CD_API_KEY"}),
    "social-autopilot": ("core", {"POSTIZ_API_KEY": "POSTIZ_API_KEY", "VIBEXGEN_API_TOKEN": "VIBEXGEN_API_TOKEN"}),
    "support": ("core", {"CHATWOOT_API_TOKEN": "CHATWOOT_API_TOKEN"}),
    "compliance": ("core", {}),
}
#: the apps whose modules once copied their .env into os.environ
LOADER_APPS = tuple(CASES)
#: platform settings the apps read from the environment on purpose: agentic_os reads them there too
PLATFORM_NAMES = {"OPERATOR_BASIC_AUTH", "OPERATOR_BASIC_AUTH_USER", "OPERATOR_BASIC_AUTH_PASS", "OUTREACH_BASIC_AUTH",
                  "REDEVOPS_LLM_BASE_URL",
                  # credential routes of the user's session, passed by name to the one tool that needs them (docker, ssh)
                  "SSH_AUTH_SOCK", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_CONTEXT"}


@pytest.fixture
def synthetic_env_files(monkeypatch):
    """Replace the .env read: every app directory gets the synthetic file in ``files[app]`` (absent otherwise)."""
    files = {}
    real_read = app_env._read

    def fake_read(path):
        app = path.parent.name
        if path.name == ".env" and path.parent.parent == APPS.resolve():
            return files.get(app)
        return real_read(path)
    monkeypatch.setattr(app_env, "_read", fake_read)
    app_env._reset_for_tests()
    monkeypatch.syspath_prepend(str(APPS))
    yield files
    app_env._reset_for_tests()


def _fresh_import(monkeypatch, name):
    for mod in [m for m in sys.modules if m == name or m.startswith(name.split(".")[0] + ".")]:
        monkeypatch.delitem(sys.modules, mod, raising=False)
    return importlib.import_module(name)


def _child_env() -> dict:
    out = subprocess.run([sys.executable, "-c", DUMP], env=dict(os.environ), capture_output=True, text=True, timeout=60)
    return json.loads(out.stdout)


# ── the helper ────────────────────────────────────────────────────────────────────────────────────────

def test_credentials_stay_private_and_configuration_is_set_as_before(tmp_path, monkeypatch, caplog):
    key, url = "canary-" + secrets.token_hex(12), "http://canary-" + secrets.token_hex(4) + ".invalid"
    for n in ("RDO_TEST_API_KEY", "RDO_TEST_API_URL", "RDO_TEST_FRONT_HOST", "RDO_TEST_ACCOUNT_ID"):
        monkeypatch.delenv(n, raising=False)
    (tmp_path / ".env").write_text(f"# comment\nRDO_TEST_API_KEY={key}\nRDO_TEST_API_URL = {url}\nRDO_TEST_ACCOUNT_ID=7\n"
                                   "not a setting\nRDO_TEST_ACCOUNT_ID=8\n")
    app_env._reset_for_tests()
    with caplog.at_level(logging.WARNING, logger="agentic_os.app_env"):
        s = app_env.app_settings(tmp_path)
    assert s.get("RDO_TEST_API_KEY") == key and s.get("RDO_TEST_API_URL") == url
    assert "RDO_TEST_API_KEY" not in os.environ and "RDO_TEST_API_URL" not in os.environ
    assert os.environ["RDO_TEST_ACCOUNT_ID"] == "7"                       # configuration: os.environ, first line wins
    monkeypatch.delenv("RDO_TEST_ACCOUNT_ID")
    assert sorted(s.credential_names) == ["RDO_TEST_API_KEY", "RDO_TEST_API_URL"]
    assert "RDO_TEST_API_KEY" in caplog.text and key not in caplog.text and url not in caplog.text
    assert app_env.app_settings(tmp_path) is s                            # read once per version of the file
    seen = _child_env()
    assert key not in json.dumps(seen) and url not in json.dumps(seen)


def test_the_environment_wins_over_the_file_and_a_missing_file_is_empty(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("RDO_TEST_API_KEY=from-file\n")
    app_env._reset_for_tests()
    monkeypatch.setenv("RDO_TEST_API_KEY", "from-deployment")
    assert app_env.app_settings(tmp_path).get("RDO_TEST_API_KEY") == "from-deployment"
    monkeypatch.setenv("RDO_TEST_API_KEY", "")
    assert app_env.app_settings(tmp_path).get("RDO_TEST_API_KEY") == ""   # set but empty: the environment still wins
    empty = app_env.app_settings(tmp_path / "nowhere")
    assert empty.get("RDO_TEST_X", "d") == "d" and empty.credential_names == ()


# ── every app ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("app", sorted(CASES))
def test_each_app_keeps_its_env_credentials_out_of_the_environment(app, synthetic_env_files, monkeypatch):
    module, attrs = CASES[app]
    canaries = {name: "canary-" + secrets.token_hex(12) for name in attrs.values()}
    for name in canaries:
        monkeypatch.delenv(name, raising=False)
    synthetic_env_files[app] = "".join(f"{n}={v}\n" for n, v in canaries.items()) + "RDO_TEST_APP_SETTING=1\n"
    monkeypatch.delenv("RDO_TEST_APP_SETTING", raising=False)
    mod = _fresh_import(monkeypatch, f"{app}.{module}")
    for attr, name in attrs.items():
        assert getattr(mod, attr) == canaries[name], (app, attr)          # the app's own code has its credential
        assert name not in os.environ, (app, name)                        # the process environment does not
    assert os.environ.get("RDO_TEST_APP_SETTING") == "1"                  # configuration is set as before
    seen = json.dumps(_child_env())
    assert all(v not in seen for v in canaries.values()), app


# ── the guard ─────────────────────────────────────────────────────────────────────────────────────────

def _env_credential_reads(source: str) -> list:
    out = []
    for n in ast.walk(ast.parse(source)):
        name = None
        if isinstance(n, ast.Call) and ast.unparse(n.func) in ("os.environ.get", "os.getenv") and n.args \
                and isinstance(n.args[0], ast.Constant):
            name = n.args[0].value
        elif isinstance(n, ast.Subscript) and ast.unparse(n.value) == "os.environ" and isinstance(n.ctx, ast.Load) \
                and isinstance(n.slice, ast.Constant):
            name = n.slice.value
        if isinstance(name, str) and looks_like_credential(name) and name not in PLATFORM_NAMES:
            out.append(f"line {n.lineno}: {name}")
    return out


@pytest.mark.parametrize("app", LOADER_APPS)
def test_no_app_module_reads_a_credential_from_the_environment_or_exports_its_env_file(app):
    for path in sorted((APPS / app).glob("*.py")):
        if path.name.startswith("test_") or path.name in ("conftest.py", "seed.py"):
            continue                                                      # seed.py writes the file; it does not read it
        source = path.read_text(encoding="utf-8")
        assert _env_credential_reads(source) == [], path
        assert "os.environ.setdefault(_k" not in source, path


def test_the_guard_catches_a_direct_read():
    assert _env_credential_reads('import os\nK = os.environ.get("LAGO_API_KEY", "")')
    assert _env_credential_reads('import os\nK = os.environ["CHATWOOT_API_TOKEN"]')
    assert not _env_credential_reads('import os\nP = os.environ.get("PORT", "8080")')


# ── review of #1047 (adversarial cases, pinned) ────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["GITHUB_PAT", "LAGO_WEBHOOK_HMAC", "SUPABASE_JWT", "SIGNING_KEYS", "SMTP_PASSWD_B64X",
                                  "DB_CONNECTION_STRING", "STRIPE_RESTRICTED_KEY_LIVE", "NOTION_INTEGRATION_KEY_V2",
                                  "SERVICE_BEARER"])
def test_secret_shaped_names_are_not_exported(tmp_path, monkeypatch, name):
    """F-1047-2: the credential rule (shared with child_env) covers these shapes too."""
    monkeypatch.delenv(name, raising=False)
    (tmp_path / ".env").write_text(f"{name}=synthetic-{name.lower()}\n")
    app_env._reset_for_tests()
    s = app_env.app_settings(tmp_path)
    assert name not in os.environ and s.get(name) == f"synthetic-{name.lower()}"


def test_a_name_file_secret_in_the_app_env_fills_the_credential_privately(synthetic_env_files, tmp_path, monkeypatch):
    """F-1047-1: `NAME_FILE` is a path and stays visible; secret_files fills the credential into the app's private
    settings, not into os.environ, and the app's readers (core, the operator check) see it."""
    key, pw = tmp_path / "bouncer", tmp_path / "pass"
    key.write_text("synthetic-bouncer-key\n")
    pw.write_text("synthetic-operator-pass\n")
    for n in ("CROWDSEC_BOUNCER_KEY", "CROWDSEC_BOUNCER_KEY_FILE", "SENTINEL_BASIC_AUTH_PASS", "SENTINEL_BASIC_AUTH_PASS_FILE",
              "SENTINEL_BASIC_AUTH_USER", "PARTNERS_BASIC_AUTH_USER", "PARTNERS_BASIC_AUTH_PASS"):
        monkeypatch.delenv(n, raising=False)
    synthetic_env_files["edge-sentinel"] = (f"CROWDSEC_BOUNCER_KEY_FILE={key}\nSENTINEL_BASIC_AUTH_PASS_FILE={pw}\n"
                                            "SENTINEL_BASIC_AUTH_USER=ops\n")
    core = _fresh_import(monkeypatch, "edge-sentinel.core")
    security = importlib.import_module("edge-sentinel.security")
    assert core.CROWDSEC_BOUNCER_KEY == "synthetic-bouncer-key"
    assert os.environ.get("CROWDSEC_BOUNCER_KEY_FILE") == str(key)          # the path is configuration
    assert "CROWDSEC_BOUNCER_KEY" not in os.environ and "SENTINEL_BASIC_AUTH_PASS" not in os.environ
    assert security.operator_credential_configured()
    assert "synthetic-bouncer-key" not in json.dumps(_child_env())


def test_no_app_process_loads_the_kernel_readers_of_app_settings():
    """F-1047-3: agentic_os.integrations.{erpnext,chatwoot,lago,umami} and dashboards.sources read the URLs and keys an
    app's .env used to export from os.environ. No app module imports them, so no app process depends on the export; this
    pins it (an app that starts importing one must pass the values through its SETTINGS instead)."""
    banned = ("agentic_os.integrations.erpnext", "agentic_os.integrations.chatwoot", "agentic_os.integrations.lago",
              "agentic_os.integrations.umami", "agentic_os.integrations.twenty", "agentic_os.dashboards.sources",
              "agentic_os.integrations.live")
    for app in LOADER_APPS:
        for path in sorted((APPS / app).rglob("*.py")):
            if path.name.startswith("test_"):
                continue
            for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
                for m in mods:
                    assert not m.startswith(banned), (path, m)
