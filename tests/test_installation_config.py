"""Workstream B, part 3: one configuration per installation and the readers of it.

* canonical model names with their older aliases (agentic_os/llm_env.py);
* the installation's view (agentic_os/installation_config.py): linked suite services, the suite's generated model environment, the suite's
  connection manifest, the ``config`` command and the browser routes;
* the readers: governed apps (llm_settings + llm), the hosted Sidekick, the mission planner and bootstrap, and what Summary / "Your stack"
  report (audit TF-1).

Every model server and business app here is a real local HTTP server on 127.0.0.1 that this test starts; nothing else is contacted.
"""
from __future__ import annotations

import base64
import json
import os
import stat
import threading
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agentic_os import desktop_config_cli as ccli
from agentic_os import desktop_credentials as dc
from agentic_os import installation_config as ic
from agentic_os import llm_env
from agentic_os.model_egress import ModelEgress
from agentic_os.user_context.model import ContextError

KEY = "sk-test-installation-0007-not-real"
APP_KEY = "twenty-test-key-0008-not-real"
STORE_KEY = bytes(range(11, 43))

_MODEL_NAMES = llm_env.all_names() + ("REDEVOPS_LLM_SETTINGS_FILE", "REDEVOPS_LLM_IN_BOUNDARY_HOSTS", "REDEVOPS_PRIVACY_MODE", "MISSION_PLANNER_THINKING",
                                       "OPENAI_API_KEY", "OPENAI_BASE_URL", "SIDEKICK_MODEL_BASE_URL", "SIDEKICK_MODEL_NAME", "SIDEKICK_MODEL_API_KEY",
                                       "RDO_LLM_BASE_URL", "RDO_LLM_MODEL", "RDO_LLM_API_KEY", "MISSION_PLANNER_BASE_URL", "MISSION_PLANNER_MODEL",
                                       "MISSION_PLANNER_API_KEY", "CHAT_LLM_BASE_URL", "CHAT_LLM_MODEL", "AGENT_LLM_KEY", "CR_UPSTREAM_API_KEY",
                                       "REDEVOPS_LLM_KEY", "AGENTIC_OS_LOCAL_AGENTS_DIR")


class Fake:
    """An OpenAI-compatible model server and a Twenty-like app in one: /v1/models, /v1/chat/completions, /rest/companies."""

    def __init__(self, need_key=""):
        self.need_key, self.seen = need_key, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _ok_key(self):
                return not outer.need_key or self.headers.get("Authorization") == "Bearer " + outer.need_key

            def do_GET(self):
                outer.seen.append(("GET", self.path, self.headers.get("Authorization", ""), ""))
                if not self._ok_key():
                    return self._send(401, {"error": "no"})
                if self.path.startswith("/rest/companies"):
                    return self._send(200, {"data": {"companies": []}})
                return self._send(200, {"object": "list", "data": [{"id": "fake-a"}]})

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
                outer.seen.append(("POST", self.path, self.headers.get("Authorization", ""), body))
                if not self._ok_key():
                    return self._send(401, {"error": "no"})
                return self._send(200, {"choices": [{"message": {"content": "drafted by the fake model"}, "finish_reason": "stop"}],
                                        "usage": {"prompt_tokens": 3, "completion_tokens": 4}})

            def _send(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def chats(self):
        return [s for s in self.seen if s[0] == "POST"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    f = Fake(need_key=KEY)
    yield f
    f.close()


@pytest.fixture
def clean_env(monkeypatch):
    for n in _MODEL_NAMES:
        monkeypatch.delenv(n, raising=False)
    return monkeypatch


@pytest.fixture
def creds(tmp_path, monkeypatch):
    c = dc.DesktopCredentials(str(tmp_path / "credentials"))
    assert c.open(STORE_KEY, "macos-keychain")
    monkeypatch.setattr(dc, "CREDENTIALS", c)
    return c


@pytest.fixture
def desk(tmp_path, clean_env, creds):
    """An installed desktop's directories (as the sidecar resolves them) and its configuration."""
    home = tmp_path / "home"
    home.mkdir()
    clean_env.setenv("HOME", str(home))                               # the per-user state directory follows HOME (agentic_os/desktop_profile.py)
    clean_env.setenv("USERPROFILE", str(home))
    clean_env.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    clean_env.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    clean_env.delenv("AGENTIC_OS_SOURCES_AUDIT_PATH", raising=False)
    clean_env.setenv("AGENTIC_OS_USER_CONTEXT_DIR", str(tmp_path / "context"))
    clean_env.setenv("AGENTIC_OS_LOCAL_AGENTS_DIR", str(tmp_path / "agents"))       # the installed desktop app's sidecar (installation_config.in_desktop)
    clean_env.setattr(ModelEgress, "_listeners", [])
    clean_env.setattr(ic, "_WATCHED", weakref.WeakValueDictionary())
    eg = ModelEgress(tmp_path / "context", credentials=creds)
    cfg = ic.for_desktop(egress=eg)
    return eg, cfg


def private_dir(p: Path, *, marked: bool = True) -> Path:
    """A private folder; ``marked``: a suite state folder, as ./suite.sh makes it (its .rails-suite-state mark), where model.env may go."""
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)
    if marked:
        (p / ic.SUITE_STATE_MARKER).write_text("state folder of the rails community suite, compose project test\n")
    return p


def no_key_on_disk(root: Path, *keys: str) -> bool:
    for p in root.rglob("*"):
        if p.is_file() and "credentials" not in p.parts and not p.name.endswith(".env"):
            text = p.read_bytes().decode("utf-8", "replace")
            if any(k in text for k in keys):
                return False
    return True


# ------------------------------------------------------------------------------------------------------ one set of names
def test_a_key_comes_only_from_the_family_of_its_address(clean_env):
    """Review H-1: an address never travels with a key of another family. The canonical names take REDEVOPS_LLM_API_KEY, then OPENAI_API_KEY (the
    governed apps' key, as before); another product's address (SIDEKICK_MODEL_*, RDO_LLM_*) is not this family's."""
    assert llm_env.read({}) == llm_env.ModelEnv()
    other = llm_env.read({"OPENAI_API_KEY": "k1", "SIDEKICK_MODEL_BASE_URL": "http://127.0.0.1:1", "RDO_LLM_MODEL": "m1"})
    assert (other.base_url, other.model) == ("", "")
    new = llm_env.read({"OPENAI_API_KEY": "k1", "REDEVOPS_LLM_API_KEY": "k2", "REDEVOPS_LLM_BASE_URL": "http://127.0.0.1:2"})
    assert (new.base_url, new.api_key, new.api_key_from) == ("http://127.0.0.1:2", "k2", "REDEVOPS_LLM_API_KEY")
    old = llm_env.read({"OPENAI_API_KEY": "k1", "REDEVOPS_LLM_BASE_URL": "http://127.0.0.1:2"})
    assert (old.api_key, old.api_key_from) == ("k1", "OPENAI_API_KEY")
    assert llm_env.read({"OPENAI_API_KEY": "EMPTY"}).api_key == "" and llm_env.read({"OPENAI_API_KEY": "EMPTY"}).api_key_from == ""
    assert "k2" not in repr(new)
    # the review's attack2: a hosted Sidekick with a keyless model and an unrelated OpenAI key sends no key
    from agentic_os.sidekick_assistant import sidekick_model_from_env
    m = sidekick_model_from_env({"SIDEKICK_MODEL_BASE_URL": "https://models.example.invalid", "SIDEKICK_MODEL_NAME": "qwen", "OPENAI_API_KEY": "sk-OPENAI"})
    assert m.api_key == ""
    from agentic_os.app import llm_settings
    clean_env.setenv("SIDEKICK_MODEL_BASE_URL", "http://127.0.0.1:3")
    clean_env.setenv("SIDEKICK_MODEL_API_KEY", "sk-sidekick")
    clean_env.setenv("OPENAI_API_KEY", "sk-OPENAI")
    assert llm_settings.load_llm_settings().base_url == ""                     # governed apps do not take the Sidekick's address
    from agentic_os.mission.default_llm import resolve_llm
    c = resolve_llm({"REDEVOPS_LLM_BASE_URL": "http://127.0.0.1:4", "RDO_LLM_BASE_URL": "https://api.together.example.invalid",
                     "RDO_LLM_API_KEY": "rdo", "OPENAI_API_KEY": "sk-OPENAI"}, pair_detect=lambda: None)
    assert (c.base_url, c.api_key_env) == ("https://api.together.example.invalid", "RDO_LLM_API_KEY")       # the operator's RDO_LLM_* wins, as before


def test_the_generated_environment_has_the_canonical_names_the_api_base_and_no_empty_value():
    """Review H-2 / L-4: the base is written WITH /v1 (what <base>/chat/completions clients and the OpenAI SDKs need), only the canonical names, and
    no empty value that would blank a key another env_file gives."""
    env = llm_env.suite_environment(base_url="http://127.0.0.1:8000", model="m", api_key="k")
    assert env == {"REDEVOPS_LLM_BASE_URL": "http://127.0.0.1:8000/v1", "REDEVOPS_LLM_MODEL": "m", "REDEVOPS_LLM_API_KEY": "k",
                   "REDEVOPS_LLM_MAX_CLASSIFICATION": "customer_confidential"}               # the ceiling is always written (review N-2)
    assert llm_env.suite_environment(base_url="http://127.0.0.1:8000/v1/", model="m", max_classification="internal") == {
        "REDEVOPS_LLM_BASE_URL": "http://127.0.0.1:8000/v1", "REDEVOPS_LLM_MODEL": "m", "REDEVOPS_LLM_MAX_CLASSIFICATION": "internal"}
    assert llm_env.suite_environment(base_url="", model="", api_key="") == {}
    out = llm_env.suite_environment(base_url="https://x.example.invalid", model="m", allow_external=True)
    assert out[llm_env.ALLOW_EXTERNAL] == "https://x.example.invalid/v1"


def test_the_launcher_passes_the_canonical_names_but_never_the_sessions_consent_or_other_families():
    """Review M-5: the launcher forwards the canonical address, model and key (a fallback when the person chose nothing), never
    REDEVOPS_LLM_ALLOW_EXTERNAL from the person's shell, nor names nothing reads (OPENAI_BASE_URL, CHAT_LLM_*)."""
    names = set((Path(__file__).resolve().parents[1] / "deploy" / "launcher" / "src-tauri" / "src" / "runtime_env_names.txt").read_text().split())
    assert {llm_env.BASE_URL, llm_env.MODEL, llm_env.API_KEY} <= names
    assert not names & {llm_env.ALLOW_EXTERNAL, "OPENAI_BASE_URL", "CHAT_LLM_BASE_URL", "CHAT_LLM_MODEL", "AGENT_LLM_KEY", "CR_UPSTREAM_API_KEY",
                        "REDEVOPS_LLM_KEY"}


# ------------------------------------------------------------------------------------------------------ linked services
def test_linked_services_follow_the_address_rule_and_survive_a_restart(desk, tmp_path):
    eg, cfg = desk
    cfg.link("console", "http://127.0.0.1:8080/", label="Console")
    cfg.link("crm", "https://crm.example.invalid", label="CRM")
    for bad_id, bad_url, code in (("Bad Id", "http://127.0.0.1:1", "bad_id"), ("x", "http://192.0.2.5:80", "https_required"),
                                  ("x", "http://user:pw@127.0.0.1:1", "bad_url"), ("x", "ftp://127.0.0.1", "bad_url")):
        with pytest.raises(ContextError) as e:
            cfg.link(bad_id, bad_url)
        assert e.value.code == code
    again = ic.for_desktop(egress=eg)
    assert [(s["id"], s["url"], s["source"]) for s in again.linked_services()] == [("console", "http://127.0.0.1:8080", "person"),
                                                                                  ("crm", "https://crm.example.invalid", "person")]
    assert again.unlink("console") is True and again.unlink("console") is False
    linked = Path(ic.default_state_dir()) / ic.LINKED_FILE
    assert str(linked).startswith(str(tmp_path)) and stat.S_IMODE(os.stat(linked).st_mode) == 0o600


# ------------------------------------------------------------------------------------------------------ the suite's generated environment
def test_the_suite_gets_the_model_allowed_for_apps_with_its_key_and_follows_changes(desk, fake, tmp_path):
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    out = cfg.write_suite_env(str(suite / "model.env"))
    assert out["model"] is False and "No model is allowed for your apps" in out["words"]
    text = (suite / "model.env").read_text()
    assert "REDEVOPS_LLM_BASE_URL" not in text and text.startswith(ic.SUITE_ENV_HEADER + "\n")
    assert stat.S_IMODE(os.stat(suite / "model.env").st_mode) == 0o600
    a = eg.authorize(fake.url, categories=["question", "app_state"], model="fake-a", key=KEY, roles=["apps"])
    text = (suite / "model.env").read_text()                                   # rewritten by the change, nobody asked again (no watch needed)
    assert f"REDEVOPS_LLM_BASE_URL={fake.url}/v1\n" in text and f"REDEVOPS_LLM_API_KEY={KEY}\n" in text and "REDEVOPS_LLM_MODEL=fake-a\n" in text
    assert "REDEVOPS_LLM_KEY=" not in text and "OPENAI_" not in text and "ALLOW_EXTERNAL" not in text
    assert no_key_on_disk(tmp_path, KEY)                                       # only the credential store and the env file hold it
    eg.revoke(a.id)
    assert "REDEVOPS_LLM_BASE_URL" not in (suite / "model.env").read_text() and KEY not in (suite / "model.env").read_text()


def test_an_endpoint_not_allowed_the_apps_records_is_not_given_to_the_suite(desk, fake, tmp_path):
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    eg.authorize(fake.url, categories=["question"], model="fake-a", key=KEY)
    cfg.write_suite_env(str(suite / "model.env"))
    assert "REDEVOPS_LLM_BASE_URL" not in (suite / "model.env").read_text() and KEY not in (suite / "model.env").read_text()


def test_only_an_endpoint_that_names_the_apps_role_has_its_key_copied_to_the_suite(desk, fake, tmp_path):
    """Review M-4 / C-1 (attack1 A): an endpoint the person gave the Sidekick role only, or no role, is never copied into model.env, even when it
    may receive the apps' records."""
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    cfg.write_suite_env(str(suite / "model.env"))
    a = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-SIDEKICK-ONLY", roles=["sidekick"])
    assert "SK-SIDEKICK-ONLY" not in (suite / "model.env").read_text() and eg.for_role("apps").permitted is False
    eg.revoke(a.id)
    eg.authorize(fake.url, categories=["question", "app_state"], model="u", key="SK-NO-ROLE")
    assert "SK-NO-ROLE" not in (suite / "model.env").read_text() and cfg.status()["models"]["roles"]["apps"] is None
    p = eg.authorize("http://127.0.0.1:10", categories=["question"], model="p", roles=["planner"])
    assert eg.for_role("sidekick").authorization.model == "u"                     # never the planner-only endpoint
    eg.revoke(p.id)


def test_reading_the_endpoint_store_in_the_desktop_never_asks_itself_for_the_boundary(desk, fake, clean_env):
    """The boundary check the store runs while it reads names its hosts from the settings file and the environment only: before, it went
    through the installation's own store, which read itself again without end."""
    import sys
    from agentic_os.app import llm_settings
    eg, _ = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="u", key=KEY, roles=["apps"])
    calls = []
    real = ic.choice_from_store
    clean_env.setattr(ic, "choice_from_store", lambda *a, **k: calls.append(a) or real(*a, **k))
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(400)                     # a store that asks itself fails at once instead of looping for minutes
    try:
        assert llm_settings.load_llm_settings().source == "installation"
        assert ic.choice_from_store("apps")[0].model == "u"
    finally:
        sys.setrecursionlimit(old)
    assert len(calls) == 2                         # once per question: never from inside the read
    assert llm_settings.in_boundary_hosts() == ()


def test_an_outside_endpoint_reaches_the_suite_only_with_the_persons_consent_named(tmp_path, clean_env, creds, fake):
    clean_env.setattr(ModelEgress, "_listeners", [])
    eg = ModelEgress(tmp_path / "context", credentials=creds, in_boundary=lambda u: False)        # the address counts as outside
    with pytest.raises(ContextError):
        eg.authorize(fake.url, categories=["app_state"], model="fake-a")
    eg.authorize(fake.url, categories=["app_state"], model="fake-a", allow_external=True, key=KEY, roles=["apps"])
    cfg = ic.InstallationConfig(egress=eg, state_dir=str(private_dir(tmp_path / "state")))
    env = cfg.suite_environment()
    assert env[llm_env.ALLOW_EXTERNAL] == fake.url + "/v1" and env[llm_env.BASE_URL] == fake.url + "/v1"


@pytest.mark.parametrize("make,code", [
    (lambda d: "relative/model.env", "bad_path"),
    (lambda d: str(d / "model.txt"), "bad_path"),
    (lambda d: str(d / ".env"), "bad_path"),                           # only ever a file named model.env (review L-2)
    (lambda d: str(d / "project.env"), "bad_path"),
    (lambda d: str(d / "missing" / "model.env"), "bad_path"),
])
def test_the_env_file_goes_only_to_a_private_folder(desk, tmp_path, make, code):
    _, cfg = desk
    d = private_dir(tmp_path / "suite")
    with pytest.raises(ContextError) as e:
        cfg.write_suite_env(make(d))
    assert e.value.code == code


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_the_env_file_refuses_a_shared_folder_and_a_link(desk, tmp_path):
    _, cfg = desk
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    with pytest.raises(ContextError):
        cfg.write_suite_env(str(shared / "model.env"))
    d = private_dir(tmp_path / "suite")
    (d / "model.env").symlink_to(tmp_path / "elsewhere.env")
    with pytest.raises(ContextError):
        cfg.write_suite_env(str(d / "model.env"))
    assert not (tmp_path / "elsewhere.env").exists()


def test_a_model_env_this_app_did_not_write_is_never_replaced(desk, tmp_path):
    """Review L-2: a file named model.env without the app's header (someone else's) is left alone."""
    _, cfg = desk
    d = private_dir(tmp_path / "suite")
    (d / "model.env").write_text("OPENAI_API_KEY=theirs\n")
    with pytest.raises(ContextError) as e:
        cfg.write_suite_env(str(d / "model.env"))
    assert e.value.code == "bad_path" and (d / "model.env").read_text() == "OPENAI_API_KEY=theirs\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_a_rewrite_that_fails_after_a_revoke_removes_the_file_and_says_so(desk, fake, tmp_path):
    """Review M-2 (attack1 B): when model.env cannot be rewritten (its folder became group-writable), the revoked key never stays in it: the file
    is removed, the failure is audited and shown in the status, and revoke still revokes."""
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    cfg.write_suite_env(str(suite / "model.env"))
    c = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-STALE", roles=["apps"])
    assert "SK-STALE" in (suite / "model.env").read_text()
    os.chmod(suite, 0o770)
    try:
        assert eg.revoke(c.id) is True
        assert not (suite / "model.env").exists()
    finally:
        os.chmod(suite, 0o700)
    rec = cfg.status()["suite_env"]
    assert rec["removed"] is True and "private folder" in rec["error"]
    events = [json.loads(x)["event"] for x in eg.audit_path.read_text().splitlines()]
    assert "suite_env_failed" in events and "listener_failed" in events


def test_a_change_made_by_a_process_that_never_watched_still_rewrites_the_file(desk, fake, tmp_path, creds):
    """Review M-2 (attack1 C): the rewrite does not depend on a listener registered in the changing process."""
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    cfg.write_suite_env(str(suite / "model.env"))
    c2 = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-OTHERPROC", roles=["apps"])
    ModelEgress._listeners.clear()
    ic._WATCHED.clear()                                                              # another process: nothing registered
    ModelEgress(tmp_path / "context", credentials=creds).revoke(c2.id)
    assert "SK-OTHERPROC" not in (suite / "model.env").read_text()


def test_forgetting_the_suite_env_stops_the_rewrites_and_deletes_the_file(desk, fake, tmp_path):
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    cfg.write_suite_env(str(suite / "model.env"))
    out = ccli.handle({"op": "suite_env_forget"}, config=cfg)
    assert out["forgotten"]["removed"] is True and not (suite / "model.env").exists() and out["suite_env"] == {}
    eg.authorize(fake.url, categories=["app_state"], model="m", key=KEY, roles=["apps"])
    assert not (suite / "model.env").exists()


def test_the_resolved_model_never_prints_its_key(desk, fake):
    """Review L-1."""
    eg, cfg = desk
    eg.authorize(fake.url, categories=["app_state"], model="m", key=KEY, roles=["apps"])
    m = cfg.model_for("apps")
    assert m.api_key == KEY and KEY not in repr(m) and m.api_base == fake.url + "/v1"


# ------------------------------------------------------------------------------------------------------ the suite's connection manifest
class StubConnections:
    def __init__(self):
        self.calls = []

    def connect(self, provider, fields):
        self.calls.append((provider, dict(fields)))
        ok = fields.get("api_key") == APP_KEY
        return {"provider": provider, "state": "VERIFIED_READ" if ok else "NOT_CONNECTED", "connected": ok, "verified": ok,
                "detail": "Connected." if ok else "Twenty CRM refused the key."}

    def business_rows(self):
        return []

    def catalogue_rows(self):
        return []

    def record(self, provider):
        return None


def write_manifest(path: Path, doc) -> Path:
    path.write_text(json.dumps(doc))
    os.chmod(path, 0o600)
    return path


def test_a_manifest_links_its_services_connects_the_ones_with_keys_and_writes_the_env(desk, tmp_path):
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    suite = private_dir(tmp_path / "suite")
    m = write_manifest(suite / "connection-manifest.json", {"schema": ic.MANIFEST_SCHEMA, "env_dir": str(suite), "services": [
        {"id": "twenty", "label": "Twenty CRM", "url": "http://127.0.0.1:3000", "kind": "core",
         "connection": {"provider": "twenty", "fields": {"base_url": "http://127.0.0.1:3000", "api_key": APP_KEY}}},
        {"id": "suite-revenue", "label": "Revenue", "url": "http://127.0.0.1:8220", "kind": "suite"},
        {"id": "far", "url": "http://198.51.100.1:80"},
        {"id": "lago", "url": "http://127.0.0.1:3001", "connection": {"provider": "lago", "fields": {"api_key": "wrong"}}},
    ]})
    out = cfg.import_manifest(str(m))
    assert out["linked"] == ["twenty", "suite-revenue", "lago"] and [r["id"] for r in out["refused"]] == ["far"]
    assert [(c["provider"], c["connected"]) for c in out["connections"]] == [("twenty", True), ("lago", False)]
    assert out["suite_env"]["path"] == os.path.realpath(suite / "model.env") and (suite / "model.env").exists()
    assert APP_KEY not in json.dumps(out) and APP_KEY not in json.dumps(cfg.status())
    assert {s["source"] for s in cfg.linked_services()} == {"manifest"}
    # the manifest holds a key as text: it is kept (never deleted), and the answer advises deleting it (review R3-2)
    assert out["manifest_deleted"] is False and m.exists() and "delete the manifest" in out["words"]


def test_a_manifest_that_carried_keys_is_never_deleted_only_advised(desk, tmp_path):
    """Review R3-2 (integrator decision): a file the person chose is never deleted, by any import path; a key written as text earns advice."""
    eg, _ = desk
    cfg = ic.for_desktop(egress=eg, connections=StubConnections())
    suite = private_dir(tmp_path / "suite")
    m = write_manifest(suite / "connection-manifest.json", {"schema": ic.MANIFEST_SCHEMA, "services": [
        {"id": "twenty", "url": "http://127.0.0.1:3000",
         "connection": {"provider": "twenty", "fields": {"base_url": "http://127.0.0.1:3000", "api_key": APP_KEY}}}]})
    before = m.read_bytes()
    out = cfg.import_manifest(str(m))
    assert out["connections"][0]["connected"] is True
    assert out["manifest_deleted"] is False and m.read_bytes() == before and "delete the manifest" in out["words"] and APP_KEY not in json.dumps(out)
    keyless = write_manifest(suite / "keyless.json", {"schema": ic.MANIFEST_SCHEMA, "services": [{"id": "console", "url": "http://127.0.0.1:8080"}]})
    out = cfg.import_manifest(str(keyless))
    assert out["manifest_deleted"] is False and keyless.exists() and "words" not in out


@pytest.mark.parametrize("doc,mode,code", [
    ({"schema": "something/else", "services": []}, 0o600, "bad_manifest"),
    ({"schema": ic.MANIFEST_SCHEMA}, 0o600, "bad_manifest"),
    ({"schema": ic.MANIFEST_SCHEMA, "services": []}, 0o666, "bad_manifest"),
])
def test_a_manifest_that_is_not_one_or_that_others_can_change_is_refused(desk, tmp_path, doc, mode, code):
    eg, _ = desk
    cfg = ic.for_desktop(egress=eg, connections=StubConnections())
    p = write_manifest(tmp_path / "m.json", doc)
    os.chmod(p, mode)
    with pytest.raises(ContextError) as e:
        cfg.import_manifest(str(p))
    assert e.value.code == code
    with pytest.raises(ContextError):
        cfg.import_manifest("relative.json")


# ------------------------------------------------------------------------------------------------------ the config command
def enc(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def test_the_config_command_answers_status_link_and_connect_without_printing_a_key(desk, fake, tmp_path):
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    eg.authorize(fake.url, categories=["question"], model="fake-a", key=KEY)
    st = ccli.handle({"credentials_key": enc(STORE_KEY), "credentials_store": "macos-keychain", "op": "status"}, config=cfg)
    assert st["ok"] and st["schema"] == ic.SCHEMA and st["credentials"]["store"] == "macos-keychain"
    assert st["models"]["endpoints"][0]["key_stored"] is True and st["models"]["roles"]["sidekick"] == st["models"]["serving"]
    linked = ccli.handle({"op": "link", "id": "console", "url": "http://127.0.0.1:8080"}, config=cfg)
    assert linked["linked_services"][0]["source"] == "launcher"
    conn = ccli.handle({"op": "connect", "provider": "twenty", "fields": {"base_url": "http://127.0.0.1:3000", "api_key": APP_KEY}}, config=cfg)
    assert conn["outcome"]["verified"] is True
    bad = ccli.handle({"op": "link", "id": "x", "url": "http://192.0.2.5"}, config=cfg)
    assert bad == {"ok": False, "error": "https_required", "words": bad["words"]}
    for res in (st, linked, conn, bad):
        assert KEY not in json.dumps(res) and APP_KEY not in json.dumps(res) and enc(STORE_KEY) not in json.dumps(res)
    assert ccli.parse_request(b'{"op": "nope"}') is None and ccli.parse_request(b"not json") is None


def test_the_sidecar_entry_takes_the_config_command_without_arguments():
    import importlib.util
    spec = importlib.util.spec_from_file_location("sidecar_main_b", Path(__file__).resolve().parents[1] / "packaging" / "sidecar_main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.parse_args(["config"]) == ("config", ())
    assert mod.parse_args(["config", "--x"]) == ("error", ())
    assert mod.parse_args(["config", "--help"]) == ("help", ())
    assert "config" in mod.USAGE and "launch" not in mod.USAGE.split("config", 1)[1].split("\n  ", 2)[0]


# ------------------------------------------------------------------------------------------------------ readers: governed apps
def test_a_governed_app_in_the_desktop_uses_the_model_allowed_for_apps(desk, fake):
    from agentic_os.app import llm, llm_settings
    from agentic_os.governance.classification import DataClassification as DC
    eg, _ = desk
    assert llm_settings.load_llm_settings().source == "env" and llm.governed_text("hello") is None           # nothing allowed: nothing sent
    eg.authorize(fake.url, categories=["question"], model="fake-a", key=KEY)
    assert llm.governed_text("hello") is None and fake.chats == []                                           # questions only: not the apps' records
    eg.authorize(fake.url, categories=["app_state"], model="fake-b", key=KEY, roles=["apps"])
    st = llm_settings.load_llm_settings()
    assert (st.source, st.base_url, st.model, st.key_ref) == ("installation", fake.url + "/v1", "fake-b", llm_settings.INSTALLATION_REF)
    assert KEY not in repr(st)
    assert llm.governed_text("draft a reply to the customer", classifications=(DC.CUSTOMER_CONFIDENTIAL,)) == "drafted by the fake model"
    assert fake.chats[-1][1] == "/v1/chat/completions" and fake.chats[-1][2] == "Bearer " + KEY and json.loads(fake.chats[-1][3])["model"] == "fake-b"


def test_secret_data_never_reaches_an_endpoint_allowed_only_the_apps_records_and_every_send_is_audited(desk, fake):
    """Review M-1 (attack3): the person allowed records and figures (CUSTOMER_CONFIDENTIAL), so SECRET is refused before anything is sent, and the
    send that is made is in the model-egress audit (sizes and a digest, never the content)."""
    from agentic_os.app import llm
    from agentic_os.governance.classification import DataClassification as DC
    eg, _ = desk
    a = eg.authorize(fake.url, categories=["app_state"], model="m", key=KEY, roles=["apps"])
    assert llm.governed_text("db password is hunter2", classifications=(DC.SECRET,)) is None and fake.chats == []
    assert llm.governed_text("draft the reply", classifications=(DC.CUSTOMER_CONFIDENTIAL,)) == "drafted by the fake model"
    lines = [json.loads(x) for x in eg.audit_path.read_text().splitlines()]
    sends = [x for x in lines if x["event"] == "send"]
    assert len(sends) == 1 and sends[0]["endpoint"] == a.id and sends[0]["source"] == "governed_app"
    assert [x["event"] for x in lines if x.get("source") == "governed_app"] == ["send", "reply"]          # the send before, the outcome after
    assert "draft the reply" not in eg.audit_path.read_text() and "hunter2" not in eg.audit_path.read_text()


class StrictModel:
    """Like vLLM / Ollama: only /v1/models and /v1/chat/completions exist; anything else is 404 (review H-2)."""

    def __init__(self):
        self.seen = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj=None):
                raw = json.dumps(obj).encode() if obj is not None else b""
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                outer.seen.append(self.path)
                return self._send(200, {"object": "list", "data": [{"id": "m", "object": "model"}]}) if self.path == "/v1/models" else self._send(404)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length", 0)))
                outer.seen.append(self.path)
                if self.path != "/v1/chat/completions":
                    return self._send(404)
                return self._send(200, {"choices": [{"message": {"content": "ok-strict"}, "finish_reason": "stop"}], "usage": {}})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_a_suite_service_reading_model_env_calls_the_right_path_on_a_strict_server(desk, tmp_path, clean_env):
    """Review H-2 (attack5): authorized as <base>/v1, written to model.env, read by a separate service: the call reaches /v1/chat/completions."""
    eg, cfg = desk
    strict = StrictModel()
    try:
        eg.authorize(strict.url + "/v1", categories=["app_state"], model="m", roles=["apps"])
        env = cfg.suite_environment()
        assert env["REDEVOPS_LLM_BASE_URL"] == strict.url + "/v1"
        clean_env.delenv("AGENTIC_OS_LOCAL_AGENTS_DIR")                                 # a suite service, not the desktop sidecar
        clean_env.delenv("AGENTIC_OS_USER_CONTEXT_DIR")
        for k, v in env.items():
            clean_env.setenv(k, v)
        from agentic_os.app import llm
        assert llm.governed_text("hi") == "ok-strict" and strict.seen[-1] == "/v1/chat/completions"
    finally:
        strict.close()


def test_in_the_desktop_the_persons_choice_wins_over_the_shell(desk, fake, clean_env):
    """Review M-5: in the installed app the endpoint chosen in Settings > Models wins over the shell's variables; the environment is only the
    fallback when nothing is chosen, and the shell's REDEVOPS_LLM_ALLOW_EXTERNAL is never consent there."""
    from agentic_os.app import llm, llm_settings
    eg, _ = desk
    clean_env.setenv("REDEVOPS_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    clean_env.setenv("OPENAI_API_KEY", "sk-env-alias")
    st = llm_settings.load_llm_settings()
    assert st.source == "env" and st.base_url == "http://127.0.0.1:9/v1" and llm_settings.llm_api_key(st) == "sk-env-alias"        # nothing chosen
    eg.authorize(fake.url, categories=["app_state"], model="fake-b", key=KEY, roles=["apps"])
    st = llm_settings.load_llm_settings()
    assert st.source == "installation" and st.base_url == fake.url + "/v1" and llm_settings.llm_api_key(st) == KEY
    clean_env.setenv("REDEVOPS_LLM_BASE_URL", "https://models.example.invalid/v1")
    clean_env.setenv("REDEVOPS_LLM_ALLOW_EXTERNAL", "https://models.example.invalid/v1")
    eg2_settings = llm_settings._env_settings()                                                                   # noqa: SLF001
    assert eg2_settings.allow_external == "" and llm.consented_external_endpoint(eg2_settings) is None


def test_an_outside_endpoint_needs_the_named_consent(clean_env):
    from agentic_os.app import llm
    clean_env.setenv("REDEVOPS_LLM_BASE_URL", "https://models.example.invalid/v1")
    clean_env.setenv("REDEVOPS_LLM_MODEL", "big")
    assert llm.default_in_boundary_endpoint() is None and llm.consented_external_endpoint() is None
    clean_env.setenv("REDEVOPS_LLM_ALLOW_EXTERNAL", "https://other.example.invalid")
    assert llm.consented_external_endpoint() is None                                             # consent for another address
    clean_env.setenv("REDEVOPS_LLM_ALLOW_EXTERNAL", "https://models.example.invalid")
    ep = llm.consented_external_endpoint()
    assert ep is not None and ep.boundary.value == "external" and ep.accepts.value == "customer_confidential"
    clean_env.setenv("REDEVOPS_PRIVACY_MODE", "strict_private")
    assert llm.consented_external_endpoint() is None


def test_a_changed_choice_never_sends_the_old_settings_with_another_key(desk, fake):
    from agentic_os.app import llm_settings
    eg, _ = desk
    a = eg.authorize(fake.url, categories=["app_state"], model="fake-b", key=KEY, roles=["apps"])
    st = llm_settings.load_llm_settings()
    eg.revoke(a.id)
    with pytest.raises(llm_settings.LLMKeyUnavailable):
        llm_settings.llm_api_key(st)


# ------------------------------------------------------------------------------------------------------ readers: Sidekick and the mission
def test_hosted_deployments_are_unchanged_by_the_canonical_names(clean_env, tmp_path):
    """Review H-3 (attack4 / base2): a hosted deployment that sets REDEVOPS_LLM_BASE_URL for its governed apps does not start a planner model or a
    hosted Sidekick model, as before; each of those reads only its own names."""
    clean_env.setenv("AGENTIC_OS_USER_CONTEXT_DIR", str(tmp_path / "ctx"))
    clean_env.setenv("REDEVOPS_LLM_BASE_URL", "https://models.example.invalid/v1")
    clean_env.setenv("REDEVOPS_LLM_MODEL", "big")
    clean_env.setenv("OPENAI_API_KEY", "sk-OPENAI")
    from agentic_os.app import llm
    assert llm.default_in_boundary_endpoint() is None and llm.consented_external_endpoint() is None
    from agentic_os.mission import models
    from agentic_os.mission.factory import default_planner
    assert models.OpenAICompatModel.from_env() is None and type(default_planner()).__name__ == "TemplatePlanner"
    from agentic_os.sidekick_assistant import sidekick_model_from_env
    assert sidekick_model_from_env() is None
    clean_env.setenv("SIDEKICK_MODEL_BASE_URL", "http://127.0.0.1:2")
    assert sidekick_model_from_env().api_key == ""                     # its own names only: no OPENAI_API_KEY with the Sidekick's address
    clean_env.setenv("MISSION_PLANNER_BASE_URL", "http://127.0.0.1:7")
    clean_env.setenv("MISSION_PLANNER_API_KEY", "kp")
    p = models.OpenAICompatModel.from_env()
    assert p.base_url == "http://127.0.0.1:7" and p.api_key == "kp"


def test_the_desktop_planner_uses_the_endpoint_allowed_for_planning_through_the_audit(desk, fake, clean_env):
    from agentic_os.mission import models
    from agentic_os.mission.default_llm import resolve_llm
    eg, _ = desk
    assert models.OpenAICompatModel.from_env() is None
    eg.authorize(fake.url, categories=["question"], model="fake-a", key=KEY, roles=["planner"])
    planner = models.OpenAICompatModel.from_env()
    assert isinstance(planner, models.ThinkModelOverEgress)
    assert planner.complete("plan the follow-up") == "drafted by the fake model" and fake.chats[-1][2] == "Bearer " + KEY
    audit = (Path(os.environ["AGENTIC_OS_USER_CONTEXT_DIR"]) / "model-egress-audit.jsonl").read_text()
    assert '"n_planner": 1' in audit and "plan the follow-up" not in audit
    assert resolve_llm(pair_detect=lambda: None, local_probe=lambda *a, **k: None).source != "installation"     # the bootstrap is unchanged
    clean_env.delenv("AGENTIC_OS_LOCAL_AGENTS_DIR")
    assert models.OpenAICompatModel.from_env() is None                                                  # not the desktop: no store reader


def test_the_model_client_never_follows_a_redirect_with_the_key(clean_env):
    """Pre-existing (review): the Sidekick / planner model client does not forward its Authorization header across a redirect."""
    from agentic_os.sidekick_assistant import OpenAICompatModel
    other = Fake()
    seen = []

    class R(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", other.url + "/v1/chat/completions")
            self.send_header("content-length", "0")
            self.end_headers()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), R)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        m = OpenAICompatModel(f"http://127.0.0.1:{srv.server_address[1]}", "m", api_key=KEY)
        assert m.complete("s", "u") == "" and seen and other.seen == []
    finally:
        srv.shutdown()
        srv.server_close()
        other.close()


# ------------------------------------------------------------------------------------------------------ TF-1: Summary says what is set up
@pytest.fixture
def world(tmp_path, monkeypatch, creds, clean_env):
    import agentic_os.projects_api as pa
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    monkeypatch.setattr(ModelEgress, "_listeners", [])
    monkeypatch.setattr(ic, "_WATCHED", weakref.WeakValueDictionary())
    from tests._desktop_world import DesktopWorld
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def test_summary_and_your_stack_report_the_model_in_use_and_the_verified_apps(world, fake):
    from tests._desktop_world import PROJECT
    ov = world.get(f"/api/projects/{PROJECT}/overview").json()
    assert ov["runtime"]["models"] == [] and ov["apps"] == [] and ov["runtime"]["apps"] == []
    a = world.post("/api/model-egress", {"url": fake.url, "model": "fake-a", "categories": ["question"], "key": KEY}).json()["authorization"]
    app_fake = Fake(need_key=APP_KEY)
    try:
        r = world.post("/api/apps/twenty/connect", {"fields": {"base_url": app_fake.url, "api_key": APP_KEY}})
        assert r.status_code == 200 and r.json()["verified"] is True, r.text
    finally:
        app_fake.close()
    ov = world.get(f"/api/projects/{PROJECT}/overview").json()
    assert ov["runtime"]["models"][0]["name"] == "fake-a" and ov["runtime"]["models"][0]["detail"] == "Selected"
    assert ov["runtime"]["models"][0]["role"] == "primary" and ov["runtime"]["models"][0]["state"] == "ok"
    assert [x["provider"] for x in ov["apps"]] == ["twenty"] and ov["runtime"]["apps"] == [{"name": "Twenty CRM", "state": "ok"}]
    view = world.get("/api/installation-config").json()
    assert view["models"]["serving"] == a["id"] and [c["provider"] for c in view["connections"] if c["connected"]] == ["twenty"]
    assert view["models"]["role_models"]["sidekick"]["model"] == "fake-a" and view["models"]["role_models"]["apps"] is None
    assert next(c for c in view["connections"] if c["provider"] == "twenty")["address"] == app_fake.url
    assert KEY not in json.dumps(view) and APP_KEY not in json.dumps(view) and APP_KEY not in json.dumps(ov)


def test_the_configuration_routes_are_the_persons_only(world, tmp_path):
    from fastapi.testclient import TestClient
    from tests._desktop_world import BASE
    anon = TestClient(world.app, base_url=BASE, raise_server_exceptions=False)
    assert anon.get("/api/installation-config").status_code in (401, 403)
    assert anon.post("/api/installation-config/linked", json={"id": "x", "url": "http://127.0.0.1:1"}).status_code in (401, 403)
    r = world.post("/api/installation-config/linked", {"id": "console", "url": "http://127.0.0.1:8080", "label": "Console"})
    assert r.status_code == 200 and r.json()["linked_services"][0]["id"] == "console"
    suite = private_dir(tmp_path / "suite")
    r = world.post("/api/installation-config/suite-env", {"path": str(suite / "model.env")})
    assert r.status_code == 200 and r.json()["written"]["model"] is False
    assert world.delete("/api/installation-config/linked/console").json()["unlinked"] is True
    r = world.post("/api/installation-config/import", {"path": str(tmp_path / "nothing.json")})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "not_found"


def test_the_apps_role_names_its_model_in_the_view(world, fake):
    """Release gate (run b3): /api/installation-config names the connected model under the apps role."""
    a = world.post("/api/model-egress", {"url": fake.url, "model": "fake-a", "categories": ["app_state"], "key": KEY, "roles": ["apps"]})
    assert a.status_code == 200, a.text
    view = world.get("/api/installation-config").json()
    assert view["models"]["role_models"]["apps"] == {"id": a.json()["authorization"]["id"], "model": "fake-a", "url": fake.url, "boundary": "inside"}
    assert view["models"]["roles"]["apps"] == a.json()["authorization"]["id"]


def test_save_tests_the_endpoint_and_keeps_a_failing_one_only_when_asked(world, fake):
    """Release gate (run b3): Save asks /v1/models and makes one short chat call; a failing endpoint is refused with the result, and kept only
    with "save anyway"."""
    dead = "http://127.0.0.1:9"
    r = world.post("/api/model-egress", {"url": dead, "model": "m", "categories": ["question"]})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "test_failed" and r.json()["detail"]["check"]["ok"] is False
    assert world.get("/api/model-egress").json()["endpoints"] == []
    r = world.post("/api/model-egress", {"url": dead, "model": "m", "categories": ["question"], "save_anyway": True})
    assert r.status_code == 200 and r.json()["check"] is None
    wrong = world.post("/api/model-egress", {"url": fake.url, "model": "fake-a", "categories": ["question"], "key": "sk-wrong"})
    assert wrong.status_code == 422 and "refused the key" in wrong.json()["detail"]["detail"] and "sk-wrong" not in wrong.text
    ok = world.post("/api/model-egress", {"url": fake.url, "model": "fake-a", "categories": ["question"], "key": KEY})
    assert ok.status_code == 200 and ok.json()["check"]["ok"] is True and ok.json()["check"]["chat"]["ok"] is True
    from agentic_os import desktop_model_cli as mcli
    eg = world.app.state.user_context.egress
    bad = mcli.handle({"op": "authorize", "url": dead, "model": "m", "categories": ["question"]}, egress=eg)
    assert bad["ok"] is False and bad["error"] == "test_failed"
    assert mcli.handle({"op": "authorize", "url": dead, "model": "m2", "categories": ["question"], "save_anyway": True}, egress=eg)["ok"] is True


def test_a_connected_agent_sees_models_and_apps_by_state_only(world, fake):
    """Review M-3: an agent with projects.read gets no model address, boundary or role and no app account through projects.get_status."""
    from tests._desktop_world import PROJECT
    world.post("/api/model-egress", {"url": fake.url, "model": "fake-a", "categories": ["question"], "key": KEY, "roles": ["sidekick"]})
    app_fake = Fake(need_key=APP_KEY)
    try:
        assert world.post("/api/apps/twenty/connect", {"fields": {"base_url": app_fake.url, "api_key": APP_KEY}}).status_code == 200
        agent = world.connect_agent(["projects.read"])
        out = agent.invoke("projects.get_status", project_id=PROJECT)
        s = json.dumps(out)
        assert fake.url not in s and app_fake.url not in s and KEY not in s and APP_KEY not in s
        body = out.get("output") or {}
        assert body["runtime"]["models"] == [{"state": "ok"}] and all(set(a) == {"name", "state"} for a in body["apps"])
        assert "boundary" not in s and "sidekick" not in s
        # the configuration routes are the person's: an agent's bearer is refused there
        from fastapi.testclient import TestClient
        from tests._desktop_world import BASE
        c = TestClient(world.app, base_url=BASE, raise_server_exceptions=False)
        assert c.get("/api/installation-config", headers={"Authorization": "Bearer " + agent.token}).status_code in (401, 403)
    finally:
        app_fake.close()


# ── delta review of 6ce9ac03 (N-1 .. N-6) and the suite manifest's key references ─────────────────────────────────────────────
@pytest.fixture
def shell_model():
    """The model the shell the app was started from points at (REDEVOPS_LLM_BASE_URL + OPENAI_API_KEY): it must receive nothing while the
    person's own choice exists."""
    f = Fake()
    yield f
    f.close()


def _shell_points_at(env, server):
    env.setenv("REDEVOPS_LLM_BASE_URL", server.url + "/v1")
    env.setenv("OPENAI_API_KEY", "sk-SHELL-not-real")


def test_a_chosen_endpoint_whose_key_cannot_be_read_makes_no_call_and_never_falls_back_to_the_shell(desk, fake, shell_model, clean_env):
    """Review N-1 (attacks_r2 M-5 reproduction): the person chose an apps endpoint, its kept key cannot be read now (the credential store is
    not open): governed apps call nothing, the shell's endpoint gets nothing, and the configuration says why."""
    from agentic_os.app import llm, llm_settings
    eg, cfg = desk
    _shell_points_at(clean_env, shell_model)
    eg.authorize(fake.url, categories=["app_state"], model="fake-a", key=KEY, roles=["apps"])
    assert llm.governed_text("draft the reply") == "drafted by the fake model"             # usable: the person's endpoint answers
    # the same store folder, not opened now (its key file is there: a key whose file is gone is missing, B8-01 N-FD1)
    clean_env.setattr(dc, "CREDENTIALS", dc.DesktopCredentials(str(Path(eg.dir).parent / "credentials")))
    st = llm_settings.load_llm_settings()
    assert st.source == "installation" and st.base_url == "" and "cannot be read" in st.problem
    assert llm.governed_text("draft the reply") is None and llm.governed_text("db password", classifications=()) is None
    assert shell_model.seen == [], "the shell's endpoint was asked in place of the person's choice"
    assert "cannot be read" in ic.for_desktop(egress=ModelEgress(eg.dir)).status()["models"]["problems"]["apps"]
    assert llm_settings.model_settings_problem() == st.problem


def test_a_chosen_endpoint_that_needs_consent_again_makes_no_call_and_never_falls_back_to_the_shell(desk, shell_model, clean_env):
    """Review N-1: the person's endpoint needs their confirmation again (its address no longer counts as inside): nothing is sent anywhere."""
    from agentic_os.app import llm, llm_settings
    eg, cfg = desk
    clean_env.setenv("REDEVOPS_LLM_IN_BOUNDARY_HOSTS", "models.example.invalid")
    eg.authorize("http://models.example.invalid:8000", categories=["app_state"], model="m", roles=["apps"])
    clean_env.delenv("REDEVOPS_LLM_IN_BOUNDARY_HOSTS")                                    # the host is no longer inside
    _shell_points_at(clean_env, shell_model)
    assert eg.list()[0].needs_consent is True
    st = llm_settings.load_llm_settings()
    assert st.source == "installation" and "confirmation again" in st.problem
    assert llm.governed_text("draft the reply") is None and shell_model.seen == []
    assert "confirmation again" in cfg.status()["models"]["problems"]["apps"]


def test_without_a_choice_for_the_apps_the_shell_still_answers_in_the_desktop(desk, shell_model, clean_env):
    """Review N-1, the other side: the environment answers when the person chose nothing for their apps (a Sidekick-only endpoint is not a
    choice for the apps)."""
    from agentic_os.app import llm, llm_settings
    eg, _ = desk
    eg.authorize("http://127.0.0.1:9", categories=["question"], model="s", roles=["sidekick"])
    _shell_points_at(clean_env, shell_model)
    st = llm_settings.load_llm_settings()
    assert st.source == "env" and st.problem == "" and llm_settings.model_settings_problem() == ""
    assert llm.governed_text("hello") == "drafted by the fake model" and len(shell_model.chats) == 1


def test_in_the_desktop_the_persons_choice_wins_over_a_settings_file_and_the_shells_planner(desk, fake, shell_model, clean_env, tmp_path):
    """Review N-4: REDEVOPS_LLM_SETTINGS_FILE and MISSION_PLANNER_* from the shell no longer beat the person's choice in the desktop app; a
    planner choice that cannot be used gives the template planner, not the shell's."""
    from agentic_os.app import llm_settings
    from agentic_os.mission import models
    eg, _ = desk
    f = tmp_path / "llm-settings.json"
    f.write_text(json.dumps({"base_url": shell_model.url + "/v1", "model": "shell-model", "key_ref": ""}))
    os.chmod(f, 0o600)
    clean_env.setenv("REDEVOPS_LLM_SETTINGS_FILE", str(f))
    clean_env.setenv("MISSION_PLANNER_BASE_URL", shell_model.url + "/v1")
    assert llm_settings.load_llm_settings().source == "file"                              # nothing chosen: the file answers, as before
    assert isinstance(models.OpenAICompatModel.from_env(), models.OpenAICompatModel)       # nothing chosen: the shell's planner, as before
    eg.authorize(fake.url, categories=["question", "app_state"], model="fake-a", key=KEY, roles=["apps", "planner"])
    st = llm_settings.load_llm_settings()
    assert st.source == "installation" and st.base_url == fake.url + "/v1"
    planner = models.OpenAICompatModel.from_env()
    assert isinstance(planner, models.ThinkModelOverEgress) and planner.complete("plan it") == "drafted by the fake model"
    clean_env.setattr(dc, "CREDENTIALS", dc.DesktopCredentials(str(tmp_path / "credentials")))     # the same store, not opened now
    assert models.OpenAICompatModel.from_env() is None and llm_settings.load_llm_settings().base_url == ""
    assert shell_model.seen == []


def test_model_env_carries_the_ceiling_and_a_suite_service_honours_it(desk, tmp_path, clean_env):
    """Review N-2: a suite service reading model.env no longer treats the person's endpoint as accepting SECRET: the desktop writes the ceiling
    of what the person allowed it, and a governed app in that service refuses anything above it before sending."""
    from agentic_os.app import llm
    from agentic_os.governance.classification import DataClassification as DC
    eg, cfg = desk
    strict = StrictModel()
    try:
        eg.authorize(strict.url, categories=["app_state"], model="m", roles=["apps"])
        suite = private_dir(tmp_path / "suite")
        cfg.write_suite_env(str(suite / "model.env"))
        text = (suite / "model.env").read_text()
        assert "REDEVOPS_LLM_MAX_CLASSIFICATION=customer_confidential" in text
        env = cfg.suite_environment()
        clean_env.delenv("AGENTIC_OS_LOCAL_AGENTS_DIR")                                 # a suite service, not the desktop sidecar
        clean_env.delenv("AGENTIC_OS_USER_CONTEXT_DIR")
        for k, v in env.items():
            clean_env.setenv(k, v)
        assert llm.governed_text("db password is hunter2", classifications=(DC.SECRET,)) is None and strict.seen == []
        assert llm.governed_text("draft", classifications=(DC.CUSTOMER_CONFIDENTIAL,)) == "ok-strict"
        clean_env.setenv(llm_env.MAX_CLASSIFICATION, "everything")                      # not a data class: public data only
        assert llm.governed_text("internal note", classifications=(DC.INTERNAL,)) is None
        clean_env.delenv(llm_env.MAX_CLASSIFICATION)                                     # unset (a hosted deployment): as before
        assert llm.default_in_boundary_endpoint().accepts == DC.SECRET
    finally:
        strict.close()


def test_a_governed_send_is_in_the_audit_before_it_leaves_and_nothing_leaves_without_it(desk, fake, clean_env):
    """Review N-6: the audit's send line is written before the request (the outcome after); when the audit cannot be written, nothing is
    sent."""
    from agentic_os.app import llm
    eg, _ = desk
    eg.authorize(fake.url, categories=["app_state"], model="fake-a", key=KEY, roles=["apps"])
    seen_at_send = []
    real_post = fake.server.RequestHandlerClass.do_POST

    def spy(handler):
        seen_at_send.append(eg.audit_path.read_text() if eg.audit_path.exists() else "")
        return real_post(handler)
    clean_env.setattr(fake.server.RequestHandlerClass, "do_POST", spy)
    assert llm.governed_text("draft the reply") == "drafted by the fake model"
    assert len(seen_at_send) == 1 and '"event": "send"' in seen_at_send[0] and '"source": "governed_app"' in seen_at_send[0]
    assert '"event": "reply"' not in seen_at_send[0] and '"event": "reply"' in eg.audit_path.read_text()
    eg.audit_path.unlink()
    eg.audit_path.mkdir()                                                                # the audit cannot be written now
    assert llm.governed_text("draft another") is None and len(seen_at_send) == 1


def test_your_stack_never_shows_a_planner_only_endpoint_in_use_for_sidekick(desk):
    """Review N-3: with only a planner endpoint, Summary / Your stack say nothing is in use for questions."""
    eg, _ = desk
    eg.authorize("http://127.0.0.1:9", categories=["question"], model="p", roles=["planner"])
    rows = ic.runtime_models(eg)
    assert [r["detail"] for r in rows] == ["Allowed, not selected"] and rows[0]["state"] == "mut"


def _keys_env(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text)
    os.chmod(path, mode)
    return path


def _ref_manifest(suite: Path, keys: Path, api_key_field, store: str = "file") -> Path:
    return write_manifest(suite / "connection-manifest.json", {"schema": ic.MANIFEST_SCHEMA, "suite": "community",
                          "secrets": {"store": store, "path": str(keys), "format": "dotenv", "mode": "0600"}, "services": [
        {"id": "twenty", "label": "Twenty CRM", "url": "http://127.0.0.1:3000", "kind": "core",
         "connection": {"provider": "twenty", "fields": {"base_url": "http://127.0.0.1:3000", "api_key": api_key_field}}},
        {"id": "metabase", "label": "Metabase", "url": "http://127.0.0.1:3010", "kind": "core"}]})


def test_a_manifest_key_reference_is_resolved_from_the_keys_file_into_the_store_and_never_shown(desk, tmp_path, caplog):
    """Integrator decision (review of #1191): the suite manifest names its keys as {"ref": NAME} in its keys file (aos.suite-manifest/v1,
    secrets.store "file", dotenv). The importer resolves them at import time; the value goes only to the connection; it is never in the
    answer, the status or a log; the manifest and the keys file stay (they hold no key / the stack needs them)."""
    import logging
    caplog.set_level(logging.DEBUG)
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    suite = private_dir(tmp_path / "suite")
    keys = _keys_env(suite / "keys.env", f"# generated\nPOSTGRES_PASSWORD=pg-not-real\nTWENTY_API_KEY={APP_KEY}\n\n")
    m = _ref_manifest(suite, keys, {"ref": "TWENTY_API_KEY"})
    out = cfg.import_manifest(str(m))
    assert conns.calls == [("twenty", {"base_url": "http://127.0.0.1:3000", "api_key": APP_KEY})]
    assert out["linked"] == ["twenty", "metabase"] and out["connections"] == [{"provider": "twenty", "connected": True, "detail": "Connected."}]
    assert out["refused"] == [] and out["manifest_deleted"] is False and m.exists() and keys.exists()
    for said in (json.dumps(out), json.dumps(cfg.status()), caplog.text, m.read_text()):
        assert APP_KEY not in said and "pg-not-real" not in said


@pytest.mark.parametrize("keys_text,code", [
    ("OTHER=1\n", "secret_ref_missing"),
    ("TWENTY_API_KEY=\n", "secret_ref_empty"),
    ("TWENTY_API_KEY=   \n", "secret_ref_empty"),
])
def test_a_missing_or_empty_key_reference_connects_nothing_and_names_the_reference(desk, tmp_path, caplog, keys_text, code):
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    suite = private_dir(tmp_path / "suite")
    m = _ref_manifest(suite, _keys_env(suite / "keys.env", keys_text), {"ref": "TWENTY_API_KEY"})
    out = cfg.import_manifest(str(m))
    assert conns.calls == [], "nothing is sent to an app whose key reference did not resolve"
    assert out["refused"] == [{"id": "twenty", "error": code, "words": out["refused"][0]["words"]}] and "TWENTY_API_KEY" in out["refused"][0]["words"]
    assert out["connections"][0]["connected"] is False and "twenty" in out["linked"]


@pytest.mark.parametrize("make,code", [
    (lambda suite: (_keys_env(suite / "keys.env", f"TWENTY_API_KEY={APP_KEY}\n", 0o644), "file"), "secrets_unsafe"),
    (lambda suite: (_keys_env(suite / "keys.env", f"TWENTY_API_KEY={APP_KEY}\n"), "vault"), "secrets_store_unknown"),
    (lambda suite: (suite / "keys.env", "file"), "secrets_missing"),
])
def test_a_keys_file_that_is_unsafe_unknown_or_absent_is_refused_before_anything_is_read(desk, tmp_path, make, code):
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    suite = private_dir(tmp_path / "suite")
    keys, store = make(suite)
    with pytest.raises(ContextError) as e:
        cfg.import_manifest(str(_ref_manifest(suite, keys, {"ref": "TWENTY_API_KEY"}, store=store)))
    assert e.value.code == code and APP_KEY not in e.value.message and conns.calls == [] and cfg.linked_services() == []


def test_a_hand_written_manifest_may_still_hold_a_key_as_text(desk, tmp_path):
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    suite = private_dir(tmp_path / "suite")
    m = write_manifest(suite / "connections.json", {"schema": ic.MANIFEST_SCHEMA, "services": [
        {"id": "twenty", "url": "http://127.0.0.1:3000", "connection": {"provider": "twenty", "fields": {"api_key": APP_KEY}}}]})
    out = cfg.import_manifest(str(m))
    assert out["connections"][0]["connected"] is True and out["manifest_deleted"] is False and m.exists()


def test_a_chosen_manifest_and_keys_file_are_imported_from_their_contents_and_no_path_in_them_is_opened(desk, tmp_path, caplog):
    """Integrator decision on #1187 (review N-1 of #1191): the launcher's Apps view imports the files the person chooses (the only way in
    the Store build's sandbox). The sidecar gets their contents; the manifest's secrets.path is not opened (it came from the page), so a
    keys file there with another value, even one others can read, plays no part; nothing is deleted; no value is shown or logged."""
    import logging
    caplog.set_level(logging.DEBUG)
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    suite = private_dir(tmp_path / "suite")
    decoy = _keys_env(suite / "keys.env", "TWENTY_API_KEY=decoy-not-this-one\n", 0o644)
    m = _ref_manifest(suite, decoy, {"ref": "TWENTY_API_KEY"})
    out = ccli.handle({"op": "import_manifest", "manifest": m.read_text(), "keys": f"# chosen\nTWENTY_API_KEY={APP_KEY}\n"}, config=cfg)
    assert out["ok"] is True
    imported = out["imported"]
    assert conns.calls == [("twenty", {"base_url": "http://127.0.0.1:3000", "api_key": APP_KEY})]
    assert imported["linked"] == ["twenty", "metabase"] and imported["refused"] == [] and imported["manifest_deleted"] is False
    assert m.exists() and decoy.exists()
    for said in (json.dumps(out), caplog.text):
        assert APP_KEY not in said and "decoy-not-this-one" not in said


def test_a_chosen_manifest_with_references_needs_its_keys_file_chosen_too(desk, tmp_path):
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    suite = private_dir(tmp_path / "suite")
    m = _ref_manifest(suite, _keys_env(suite / "keys.env", f"TWENTY_API_KEY={APP_KEY}\n"), {"ref": "TWENTY_API_KEY"})
    for keys in (None, ""):
        out = ccli.handle({"op": "import_manifest", "manifest": m.read_text(), **({} if keys is None else {"keys": keys})}, config=cfg)
        assert out["ok"] is False and out["error"] == "secrets_not_chosen" and "keys.env" in out["words"], out
    assert conns.calls == [] and cfg.linked_services() == [], "nothing is linked or sent before the keys are there"
    out = ccli.handle({"op": "import_manifest", "manifest": m.read_text(), "keys": "OTHER=1\n"}, config=cfg)
    assert out["imported"]["refused"][0]["error"] == "secret_ref_missing" and conns.calls == []
    big = ccli.handle({"op": "import_manifest", "manifest": "x" * (ic.MAX_MANIFEST + 1)}, config=cfg)
    assert big["ok"] is False and big["error"] == "bad_manifest"


def test_a_chosen_manifest_that_holds_a_key_as_text_is_left_alone_and_the_words_say_to_delete_it(desk, tmp_path):
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    doc = {"schema": ic.MANIFEST_SCHEMA, "services": [
        {"id": "twenty", "url": "http://127.0.0.1:3000", "connection": {"provider": "twenty", "fields": {"api_key": APP_KEY}}}]}
    out = cfg.import_manifest(text=json.dumps(doc))
    assert out["connections"][0]["connected"] is True and out["manifest_deleted"] is False
    assert "delete the manifest" in out["words"] and APP_KEY not in json.dumps(out)


_WATCHED_KIND = type(ic._WATCHED)                                   # the module's own registry, before any fixture replaces it


def test_a_watched_config_does_not_keep_its_server_alive(desk, tmp_path, monkeypatch):
    """CI (pytest at 63453900): every desktop create_app registered its config in a module-level dict, so no test server's stores, and
    their open files, were ever released; the suite ran out of file descriptors (select() on a descriptor above 1024). The registry
    now holds a config only while its server does."""
    import gc
    eg, _ = desk
    monkeypatch.setattr(ic, "_WATCHED", _WATCHED_KIND())
    cfg = ic.InstallationConfig(egress=eg, state_dir=str(tmp_path / "state2"))
    ic.watch(cfg)
    assert list(ic._WATCHED.values()) == [cfg]
    held = weakref.ref(cfg)
    del cfg
    gc.collect()
    assert held() is None and list(ic._WATCHED.values()) == []


# ── delta review 2 of #1190 (R3-1 .. R3-5) ────────────────────────────────────────────────────────────────────────────

FIXTURE_1191 = Path(__file__).parent / "fixtures" / "suite_manifest_1191_7e86bf2b.json"
KEYS_1191 = ("TWENTY_API_KEY=twenty-DO-NOT-STORE\nERPNEXT_API_KEY=erp-key-DO-NOT-STORE\nERPNEXT_API_SECRET=erp-secret-DO-NOT-STORE\n"
             "CHATWOOT_API_TOKEN=chatwoot-DO-NOT-STORE\nCHATWOOT_ACCOUNT_ID=1\nLAGO_API_KEY=lago-DO-NOT-STORE\nLISTMONK_API_USER=suite-api\n"
             "LISTMONK_API_TOKEN=listmonk-DO-NOT-STORE\nUMAMI_ADMIN_USER=admin\nUMAMI_ADMIN_PASS=umami-DO-NOT-STORE\nPOSTIZ_API_KEY=\n")


def _manifest_1191(suite: Path) -> dict:
    """The manifest #1191's own bootstrap code writes (suite_bootstrap.connection over its CONNECTIONS, head 7e86bf2b), pointed at ``suite``."""
    doc = json.loads(FIXTURE_1191.read_text())
    doc["env_dir"] = str(suite)
    doc["secrets"]["path"] = str(suite / "keys.env")
    return doc


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_review_r3_1_every_model_env_copy_is_rewritten_on_a_revoke(desk, fake, tmp_path):
    """The reviewer's repro: model.env written in suite A, then a manifest names suite B; a revoke used to leave the key in A's copy. Every copy
    ever written is recorded, and a revoke rewrites ALL of them."""
    eg, cfg = desk
    c = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-TWO-COPIES", roles=["apps"])
    a, b = private_dir(tmp_path / "suite-a"), private_dir(tmp_path / "suite-b")
    cfg.write_suite_env(str(a / "model.env"))
    conns = StubConnections()
    cfg2 = ic.for_desktop(egress=eg, connections=conns)
    doc = {"schema": ic.MANIFEST_SCHEMA, "env_dir": str(b), "services": [{"id": "console", "url": "http://127.0.0.1:8080"}]}
    out = cfg2.import_manifest(text=json.dumps(doc))
    assert out["suite_env"]["path"] == os.path.realpath(b / "model.env") and out["refused"] == []
    for d in (a, b):
        assert "SK-TWO-COPIES" in (d / "model.env").read_text()
    assert sorted(cfg.status()["suite_env"]["targets"]) == sorted([os.path.realpath(a / "model.env"), os.path.realpath(b / "model.env")])
    assert eg.revoke(c.id) is True
    for d in (a, b):
        assert "SK-TWO-COPIES" not in (d / "model.env").read_text(), d
    # forgetting deletes every copy
    cfg.forget_suite_env()
    assert not (a / "model.env").exists() and not (b / "model.env").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_review_r3_1_a_manifest_never_chooses_where_the_key_is_written(desk, fake, tmp_path):
    """A chosen manifest naming a private folder of this user that ./suite.sh did not make (no .rails-suite-state), the home folder, or a
    link to a suite folder: nothing is written there, and the answer names env_dir."""
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-NOWHERE", roles=["apps"])
    unmarked = private_dir(tmp_path / "synced-notes", marked=False)
    marked = private_dir(tmp_path / "suite")
    (tmp_path / "link-to-suite").symlink_to(marked)
    for env_dir in (str(unmarked), os.path.expanduser("~"), str(tmp_path / "link-to-suite"), "relative/dir"):
        out = cfg.import_manifest(text=json.dumps({"schema": ic.MANIFEST_SCHEMA, "env_dir": env_dir, "services": []}))
        assert out["suite_env"] is None and out["refused"][0]["id"] == "env_dir" and env_dir in out["refused"][0]["words"], env_dir
    assert not (unmarked / "model.env").exists() and not (marked / "model.env").exists()
    assert not os.path.exists(os.path.join(os.path.expanduser("~"), "model.env"))
    with pytest.raises(ContextError) as e:
        cfg.write_suite_env(str(unmarked / "model.env"))                           # the HTTP route and the CLI follow the same rule
    assert e.value.code == "not_suite_state"
    (unmarked / ic.SUITE_STATE_MARKER).symlink_to(marked / ic.SUITE_STATE_MARKER)  # a link is not the mark
    with pytest.raises(ContextError):
        cfg.write_suite_env(str(unmarked / "model.env"))
    assert cfg.status()["suite_env"] == {}


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_review_r3_1_a_copy_whose_suite_was_reset_is_dropped_and_the_others_rewritten(desk, fake, tmp_path):
    eg, cfg = desk
    c = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-RESET", roles=["apps"])
    a, b = private_dir(tmp_path / "suite-a"), private_dir(tmp_path / "suite-b")
    cfg.write_suite_env(str(a / "model.env"))
    cfg.write_suite_env(str(b / "model.env"))
    for f in a.iterdir():                                                          # ./suite.sh reset: files by name, then the folder
        f.unlink()
    a.rmdir()
    with pytest.raises(ContextError):
        cfg.refresh_suite_env()                                                     # said and audited
    assert "SK-RESET" in (b / "model.env").read_text()
    assert cfg.status()["suite_env"]["targets"] == [os.path.realpath(b / "model.env")]
    eg.revoke(c.id)
    assert "SK-RESET" not in (b / "model.env").read_text()


def test_review_r3_1_the_store_build_writes_nothing_and_says_what_to_put_in_model_env(desk, fake, tmp_path, monkeypatch):
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-STORE", roles=["apps"])
    monkeypatch.setattr(ic, "_store_build", lambda: True)
    suite = private_dir(tmp_path / "suite")
    out = cfg.import_manifest(text=json.dumps({"schema": ic.MANIFEST_SCHEMA, "env_dir": str(suite), "services": []}))
    env = out["suite_env"]
    assert env["store_build"] is True and env["written"] is False and not (suite / "model.env").exists()
    assert f"{llm_env.BASE_URL}={fake.url}/v1" in env["lines"] and any(l.startswith(llm_env.API_KEY + "=<") for l in env["lines"])
    assert "SK-STORE" not in json.dumps(out) and "Mac App Store" in env["words"]
    assert cfg.write_suite_env(str(suite / "model.env"))["store_build"] is True and not (suite / "model.env").exists()
    assert cfg.status()["suite_env"] == {}


@pytest.mark.parametrize("chosen", [True, False])
def test_review_r3_2_a_real_1191_manifest_holds_no_key_and_is_never_deleted(desk, tmp_path, chosen):
    """#1191's manifest (its own bootstrap code, head 7e86bf2b): Chatwoot's account_id, Umami's website_id and user name, and Listmonk's API
    user are identifiers, not keys, so no "holds keys" advice; and neither import path deletes or changes the person's file."""
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    suite = private_dir(tmp_path / "suite")
    keys = _keys_env(suite / "keys.env", KEYS_1191)
    m = write_manifest(suite / "connection-manifest.json", _manifest_1191(suite))
    before = m.read_bytes()
    out = cfg.import_manifest(text=m.read_text(), keys_text=keys.read_text()) if chosen else cfg.import_manifest(str(m))
    assert out["manifest_deleted"] is False and m.read_bytes() == before and "words" not in out, out.get("words")
    assert [p for p, _ in conns.calls] == ["twenty", "erpnext", "chatwoot", "lago", "listmonk", "umami"]
    sent = dict(conns.calls)
    assert sent["chatwoot"]["account_id"] == "1" and sent["chatwoot"]["api_token"] == "chatwoot-DO-NOT-STORE"
    assert sent["umami"]["password"] == "umami-DO-NOT-STORE" and "website_id" in sent["umami"]
    assert "postiz" in out["linked"] and "DO-NOT-STORE" not in json.dumps(out)


def test_review_r3_2_secret_fields_come_from_the_apps_setup_cards(desk):
    _, cfg = desk
    assert cfg._declared_secret("chatwoot", "api_token") and not cfg._declared_secret("chatwoot", "account_id")
    assert cfg._declared_secret("umami", "password") and not cfg._declared_secret("umami", "website_id")
    assert not cfg._declared_secret("umami", "username") and not cfg._declared_secret("listmonk", "api_user")
    assert cfg._declared_secret("erpnext", "api_secret")
    assert cfg._declared_secret("unknown-app", "token") and not cfg._declared_secret("unknown-app", "inbox_id")


def test_review_r3_3_a_deeply_nested_manifest_is_a_clean_refusal(desk):
    _, cfg = desk
    deep_text = "[" * 100000 + "]" * 100000
    out = ccli.handle({"op": "import_manifest", "manifest": deep_text}, config=cfg)
    assert out["ok"] is False and out["error"] == "bad_manifest"
    real_loads = ic.json.loads
    def deep(raw, *a, **kw):                                   # where the parser itself recurses too deep (the reviewer's Python): the same answer
        if raw.startswith("[[["):
            raise RecursionError("maximum recursion depth exceeded")
        return real_loads(raw, *a, **kw)
    import unittest.mock
    with unittest.mock.patch.object(ic.json, "loads", deep):
        out = ccli.handle({"op": "import_manifest", "manifest": deep_text}, config=cfg)
    assert out["ok"] is False and out["error"] == "bad_manifest" and "not readable JSON" in out["words"]
    assert ccli.parse_request(json.dumps({"op": "status", "x": None}).replace("null", "[" * 100000 + "]" * 100000).encode()[:200000]) is None


def test_review_r3_3_any_failure_is_one_answer_not_a_traceback(desk, monkeypatch):
    _, cfg = desk
    monkeypatch.setattr(cfg, "linked_services", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(cfg, "status", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    out = ccli.handle({"op": "status"}, config=cfg)
    assert out["ok"] is False and out["error"] == "failed" and "boom" not in out["words"]


def test_review_r3_4_keys_lines_end_only_at_line_feeds(desk, tmp_path):
    eg, _ = desk
    conns = StubConnections()
    cfg = ic.for_desktop(egress=eg, connections=conns)
    suite = private_dir(tmp_path / "suite")
    m = _ref_manifest(suite, _keys_env(suite / "keys.env", "x"), {"ref": "TWENTY_API_KEY"})
    out = cfg.import_manifest(text=m.read_text(), keys_text="OTHER=x\u2028TWENTY_API_KEY=smuggled\r\n")
    assert conns.calls == [] and out["refused"][0]["error"] == "secret_ref_missing"
    out = cfg.import_manifest(text=m.read_text(), keys_text=f"OTHER=x\u2028y\r\nTWENTY_API_KEY={APP_KEY}\r\n")
    assert conns.calls == [("twenty", {"base_url": "http://127.0.0.1:3000", "api_key": APP_KEY})]


def test_review_r3_5_a_named_settings_file_is_read_even_when_the_person_chose_a_model(desk, fake, tmp_path):
    """llm_admin edits the settings file it names: reading it must give that file, not the person's choice, or its rollback would delete it."""
    from agentic_os.app import llm_settings
    eg, _ = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-CHOICE", roles=["apps"])
    assert llm_settings.load_llm_settings().source == "installation"
    f = tmp_path / "llm.json"
    f.write_text(json.dumps({"base_url": "http://127.0.0.1:9/v1", "model": "from-file"}))
    os.chmod(f, 0o600)
    st = llm_settings.load_llm_settings(str(f))
    assert st.source != "installation" and st.model == "from-file"


# --- delta review 3 of #1190 (R5-1 .. R5-6) -------------------------------------------------------------------------------------------------


def _audit_events(eg):
    return [json.loads(x) for x in eg.audit_path.read_text().splitlines()]


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_review_r5_1_a_key_model_env_cannot_hold_is_refused_when_it_is_authorized(desk, fake, tmp_path):
    """The reviewer's repro: endpoint A in model.env, then endpoint B with a key holding a quote mark. B is refused at authorize, so A's later
    revoke still clears the file."""
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    a = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-OLD-A", roles=["apps"])
    cfg.write_suite_env(str(suite / "model.env"))
    for kw, code in (({"key": "SK-B'QUOTE"}, "bad_key"), ({"model": "m'x"}, "bad_model"), ({"model": "m\nx"}, "bad_model")):
        args = {"categories": ["question", "app_state"], "model": "m2", "roles": ["apps"], **kw}
        with pytest.raises(ContextError) as e:
            eg.authorize(fake.url, **args)
        assert e.value.code == code and "SK-B" not in e.value.message
    assert [x.id for x in eg.list()] == [a.id]
    assert eg.revoke(a.id) is True
    assert "SK-OLD-A" not in (suite / "model.env").read_text()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
@pytest.mark.parametrize("how", ["derive", "value"])
def test_review_r5_1_any_failure_before_the_copies_are_written_removes_every_copy_and_says_so(desk, fake, tmp_path, monkeypatch, how):
    """Anything that fails while the content is made (deriving the values, or a value the file cannot hold, e.g. a key read from a variable)
    removes EVERY recorded copy; the status shows the error and the audit has suite_env_failed."""
    eg, cfg = desk
    a, b = private_dir(tmp_path / "suite-a"), private_dir(tmp_path / "suite-b")
    c = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-DERIVE", roles=["apps"])
    cfg.write_suite_env(str(a / "model.env"))
    cfg.write_suite_env(str(b / "model.env"))
    if how == "derive":
        def boom(self):
            raise RuntimeError("derivation failed")
        monkeypatch.setattr(ic.InstallationConfig, "suite_environment", boom)
    else:
        monkeypatch.setattr(ic.InstallationConfig, "suite_environment", lambda self: {llm_env.API_KEY: "SK-DERIVE'Q"})
    with pytest.raises(ContextError) as e:
        cfg.refresh_suite_env()
    assert e.value.code == "suite_env_failed" and "SK-DERIVE" not in e.value.message
    assert not (a / "model.env").exists() and not (b / "model.env").exists()
    rec = cfg.status()["suite_env"]
    assert rec["removed"] is True and rec["error"].startswith("not written") and rec["targets"] == []
    ev = [x for x in _audit_events(eg) if x["event"] == "suite_env_failed"]
    assert ev and ev[-1]["removed"] is True and ev[-1]["copies"] == 2
    monkeypatch.undo()
    eg.revoke(c.id)                                                                   # nothing left to rewrite, and nothing is recreated
    assert not (a / "model.env").exists() and not (b / "model.env").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_review_r5_2_a_17th_folder_is_refused_and_every_recorded_copy_is_still_cleared(desk, fake, tmp_path):
    eg, cfg = desk
    c = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-OVERFLOW", roles=["apps"])
    suites = [private_dir(tmp_path / f"suite-{i:02d}") for i in range(ic.MAX_SUITE_TARGETS + 1)]
    for d in suites[:-1]:
        cfg.write_suite_env(str(d / "model.env"))
    with pytest.raises(ContextError) as e:
        cfg.write_suite_env(str(suites[-1] / "model.env"))
    assert e.value.code == "too_many_copies" and not (suites[-1] / "model.env").exists()
    assert len(cfg.status()["suite_env"]["targets"]) == ic.MAX_SUITE_TARGETS
    assert os.path.realpath(suites[0] / "model.env") in cfg.status()["suite_env"]["targets"]
    cfg.write_suite_env(str(suites[0] / "model.env"))                                # a folder already recorded is still accepted
    assert eg.revoke(c.id) is True
    for d in suites[:-1]:
        assert "SK-OVERFLOW" not in (d / "model.env").read_text(), d


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_review_r5_3_a_revoke_during_the_first_write_reaches_that_copy(desk, fake, tmp_path, monkeypatch):
    """The revoke runs in another thread while the FIRST copy is being written (with the values taken before the revoke). It waits for the
    write, then rewrites the copy: the key does not stay."""
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    c = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-FIRST-WRITE", roles=["apps"])
    real = ic.InstallationConfig._write_copy
    state = {"thread": None}

    def slow(self, target, body):
        if state["thread"] is None:
            assert b"SK-FIRST-WRITE" in body
            state["thread"] = threading.Thread(target=eg.revoke, args=(c.id,))
            state["thread"].start()
            for _ in range(2000):                                                    # until the revoke is stored and its listener waits
                if eg.find(c.id) is None:
                    break
                threading.Event().wait(0.005)
            threading.Event().wait(0.05)
        return real(self, target, body)

    monkeypatch.setattr(ic.InstallationConfig, "_write_copy", slow)
    cfg.write_suite_env(str(suite / "model.env"))
    state["thread"].join(15)
    assert not state["thread"].is_alive()
    assert "SK-FIRST-WRITE" not in (suite / "model.env").read_text()


@pytest.mark.skipif(os.name == "nt" or os.rename not in os.supports_dir_fd, reason="POSIX, fd-relative rename")
@pytest.mark.parametrize("swapped", ["folder", "parent"])
def test_review_r5_4_a_folder_swapped_after_the_check_gets_nothing(desk, fake, tmp_path, monkeypatch, swapped):
    """Right after the copy's last check, the suite folder (or its parent) is moved away and replaced by a link to a folder ./suite.sh did not
    mark (needs write access to a PARENT). The write goes through the folder opened without following a link, checked again once open: nothing
    reaches the other folder."""
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-SWAP", roles=["apps"])
    top = private_dir(tmp_path / "top", marked=False)
    parent = private_dir(top / "parent", marked=False)
    suite = private_dir(parent / "suite")
    elsewhere = private_dir(tmp_path / "elsewhere", marked=False)
    private_dir(elsewhere / "suite", marked=False)
    real_check = ic.InstallationConfig._check_suite_target
    calls = []

    def swap(target):
        out = real_check(target)
        calls.append(target)
        if len(calls) == 2:                                                         # the check inside the copy's write
            if swapped == "folder":
                os.rename(suite, parent / "moved")
                os.symlink(elsewhere / "suite", suite)
            else:
                os.rename(parent, top / "moved")
                os.symlink(elsewhere, parent)
        return out

    monkeypatch.setattr(ic.InstallationConfig, "_check_suite_target", staticmethod(swap))
    with pytest.raises(ContextError) as e:
        cfg.write_suite_env(str(suite / "model.env"))
    assert len(calls) == 2 and e.value.code == "suite_env_failed" and "SK-SWAP" not in e.value.message
    for f in elsewhere.rglob("*"):
        assert not (f.is_file() and "SK-SWAP" in f.read_text()), f
    assert not (elsewhere / "suite" / "model.env").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_review_r5_5_a_new_copy_written_while_an_old_one_is_dropped_is_success_not_not_written(desk, fake, tmp_path):
    """The reviewer's repro: suite A was reset, then a manifest names suite B. B is written and the answer says so, with A in `dropped`; the
    answer never says B was not written."""
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-DROPPED", roles=["apps"])
    a, b = private_dir(tmp_path / "suite-a"), private_dir(tmp_path / "suite-b")
    cfg.write_suite_env(str(a / "model.env"))
    for f in a.iterdir():
        f.unlink()
    a.rmdir()
    out = cfg.import_manifest(text=json.dumps({"schema": ic.MANIFEST_SCHEMA, "env_dir": str(b), "services": []}))
    assert out["refused"] == [] and out["suite_env"]["path"] == os.path.realpath(b / "model.env")
    assert [d["path"] for d in out["suite_env"]["dropped"]] == [os.path.realpath(a / "model.env")]
    # a folder that is gone may have been moved with the key in it: the copy waits for removal (review N-3), it is not "removed"
    assert out["suite_env"]["dropped"][0]["removed"] is False
    assert [p["path"] for p in out["suite_env"]["pending"]] == [os.path.realpath(a / "model.env")]
    assert "SK-DROPPED" in (b / "model.env").read_text()
    assert cfg.status()["suite_env"]["targets"] == [os.path.realpath(b / "model.env")]
    assert "suite_env_failed" in [x["event"] for x in _audit_events(eg)]


# --- delta review 4 of #1190 (R6-1 .. R6-7) -------------------------------------------------------------------------------------------------


def _pending_paths(cfg):
    return [p["path"] for p in cfg.status()["suite_env"].get("pending", [])]


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="POSIX modes, not root")
@pytest.mark.parametrize("how", ["chmod000", "parent_moved_away"])
def test_review_r6_1_a_copy_out_of_reach_at_a_revoke_waits_for_removal_and_is_removed_when_it_is_back(desk, fake, tmp_path, how):
    """The reviewer's repro: copies A (under vol/) and B hold the key; A's folder is unreadable (0000) or its volume is away (vol/ moved,
    as an unmounted volume). A revoke clears B; A is NOT counted removed and stays recorded as pending removal, in the status and the
    audit. Once A is back, the next change removes it."""
    eg, cfg = desk
    c = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-UNREACH", roles=["apps"])
    vol = tmp_path / "vol"
    a, b = private_dir(vol / "suite-a"), private_dir(tmp_path / "suite-b")
    cfg.write_suite_env(str(a / "model.env"))
    cfg.write_suite_env(str(b / "model.env"))
    ra = os.path.realpath(a / "model.env")
    away = tmp_path / "vol-away"
    if how == "chmod000":
        os.chmod(a, 0)
    else:
        os.rename(vol, away)
    try:
        assert eg.revoke(c.id) is True
        assert "SK-UNREACH" not in (b / "model.env").read_text()
        rec = cfg.status()["suite_env"]
        assert rec["removed"] is False and _pending_paths(cfg) == [ra] and ra not in rec["targets"]
        assert ("cannot be reached" if how == "chmod000" else "is gone. If you reset the suite, nothing is left to remove") in rec["pending"][0]["why"]
        ev = [x for x in _audit_events(eg) if x["event"] == "suite_env_failed"]
        assert ev and ev[-1]["pending"] == 1 and ev[-1]["removed"] is False
        cfg.refresh_suite_env()                                                      # still out of reach: still pending, never dropped
        assert _pending_paths(cfg) == [ra]
    finally:
        if how == "chmod000":
            os.chmod(a, 0o700)
        else:
            os.rename(away, vol)
    assert "SK-UNREACH" in (a / "model.env").read_text()                            # back, with the revoked key: the next change removes it
    eg.authorize(fake.url, categories=["question"], model="other", roles=["sidekick"])
    assert not (a / "model.env").exists() and _pending_paths(cfg) == []
    assert "suite_env_pending_removed" in [x["event"] for x in _audit_events(eg)]
    assert cfg.status()["suite_env"]["targets"] == [os.path.realpath(b / "model.env")]   # A is not written again: it was to be removed


@pytest.mark.skipif(os.name == "nt", reason="POSIX devices")
def test_review_r6_1_and_n3_n4_a_folder_that_is_gone_always_waits_for_removal(desk, fake, tmp_path):
    """A folder that is gone was removed, moved (the key still in it, review N-3) or is on a volume that is not mounted, also when the record
    has no device numbers (a record from before them, N-4): the copy always waits for removal, never counted removed."""
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-DEV", roles=["apps"])
    a, b = private_dir(tmp_path / "suite-a"), private_dir(tmp_path / "suite-b")
    cfg.write_suite_env(str(a / "model.env"))
    cfg.write_suite_env(str(b / "model.env"))
    ra, rb = os.path.realpath(a / "model.env"), os.path.realpath(b / "model.env")
    doc = json.loads(Path(cfg._path).read_text())                                   # noqa: SLF001
    assert doc["suite_env"]["devs"][ra] == os.stat(a).st_dev
    doc["suite_env"]["devs"][rb] = doc["suite_env"]["devs"][rb] + 1                 # as if B's folder lived on another volume
    Path(cfg._path).write_text(json.dumps(doc))                                     # noqa: SLF001
    for d in (a, b):
        for f in d.iterdir():
            f.unlink()
        d.rmdir()
    with pytest.raises(ContextError):
        cfg.refresh_suite_env()
    assert sorted(_pending_paths(cfg)) == sorted([ra, rb]) and cfg.status()["suite_env"]["targets"] == []


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="POSIX modes, not root")
def test_review_r6_1_forgetting_keeps_an_unreachable_copy_pending_and_never_writes_it_again(desk, fake, tmp_path):
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-FORGET", roles=["apps"])
    a = private_dir(tmp_path / "suite-a")
    cfg.write_suite_env(str(a / "model.env"))
    os.chmod(a, 0)
    try:
        out = cfg.forget_suite_env()
        assert out["removed"] is False and [p["path"] for p in out["pending"]] == [os.path.realpath(a / "model.env")]
        assert "removes it as soon as it can" in out["words"]
    finally:
        os.chmod(a, 0o700)
    eg.authorize(fake.url, categories=["question", "app_state"], model="m2", key="SK-NEWER", roles=["apps"])
    assert not (a / "model.env").exists() and cfg.status()["suite_env"] == {}


def test_review_r6_2_a_key_or_model_ending_in_a_backslash_is_refused_and_never_written(desk, fake, tmp_path, clean_env):
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-GOOD", roles=["apps"])
    cfg.write_suite_env(str(suite / "model.env"))
    for kw, code in (({"key": "SK-CANARY-BS\\"}, "bad_key"), ({"key": "SK-CANARY\\x"}, "bad_key"), ({"key": "SK-CANARY-é"}, "bad_key"),
                     ({"model": "m\\"}, "bad_model"), ({"model": "m x"}, "bad_model"), ({"model": "m\tx"}, "bad_model")):
        with pytest.raises(ContextError) as e:
            eg.authorize(fake.url, categories=["question", "app_state"], roles=["apps"], **{"model": "m2", **kw})
        assert e.value.code == code and "CANARY" not in e.value.message
    # a key read from a variable is not checked at authorize: it is never written, and every copy is removed (fail closed, R5-1)
    clean_env.setenv("SUITE_TEST_MODEL_KEY", "SK-FROM-ENV\\")
    eg.authorize(fake.url, categories=["question", "app_state"], model="m3", key_env="SUITE_TEST_MODEL_KEY", roles=["apps"])
    assert not (suite / "model.env").exists()
    rec = cfg.status()["suite_env"]
    assert rec["error"].startswith("not written") and "SK-FROM-ENV" not in json.dumps(rec)
    with pytest.raises(ContextError) as e:
        ic._env_line(llm_env.API_KEY, "abc\\")
    assert e.value.code == "bad_value" and "abc" not in e.value.message


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000/a\nX=1", "http://127.0.0.1:8000/a\rX=1", "http://127.0.0.1:8000/a\tb",
                                 "http://127.0.0.1:8000/a b", "http://127.0.0.1:8000/a\\b"])
def test_review_r6_3_an_address_with_a_line_break_or_other_unsafe_character_is_refused(desk, url):
    eg, _ = desk
    with pytest.raises(ContextError) as e:
        eg.authorize(url, categories=["question"], model="m")
    assert e.value.code == "bad_url"
    assert eg.list() == []


@pytest.mark.skipif(os.name == "nt" or os.rename not in os.supports_dir_fd, reason="POSIX, fd-relative write")
def test_review_r6_4_and_5_temporary_files_of_an_interrupted_write_are_removed_and_the_folder_is_synced(desk, fake, tmp_path, monkeypatch):
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-TEMP", roles=["apps"])
    suite = private_dir(tmp_path / "suite")
    old_dot, old_new, young = suite / ".model.env.0123456789ab.tmp", suite / "model.env.ba9876543210.tmp", suite / "model.env.aaaaaaaaaaaa.tmp"
    for f in (old_dot, old_new, young):
        f.write_text("REDEVOPS_LLM_API_KEY=SK-TEMP\n")
        os.chmod(f, 0o600)
    past = os.stat(old_dot).st_mtime - 3600
    for f in (old_dot, old_new):
        os.utime(f, (past, past))
    other = suite / "notes.tmp"
    other.write_text("not ours")
    real_fsync, synced, temp_names = os.fsync, [], []

    def watch(fd):
        st = os.fstat(fd)
        synced.append("dir" if stat.S_ISDIR(st.st_mode) else "file")
        if not stat.S_ISDIR(st.st_mode):
            temp_names.extend(n for n in os.listdir(suite) if n.endswith(".tmp") and n not in (young.name, other.name))
        return real_fsync(fd)
    monkeypatch.setattr(ic.os, "fsync", watch)
    cfg.write_suite_env(str(suite / "model.env"))
    assert not old_dot.exists() and not old_new.exists()                            # left by a crash: removed before the write
    assert young.exists() and other.exists()                                         # may be another write in progress; not ours at all
    assert temp_names and all(ic._TEMP_NAME.match(n) and not n.startswith(".") for n in temp_names)   # ./suite.sh reset's *.tmp matches it
    assert synced[-1] == "dir"                                                       # the folder is synced after the rename (R6-5)
    monkeypatch.setattr(ic.os, "fsync", real_fsync)
    cfg.forget_suite_env()                                                           # removing the copy also removes every temp file of ours
    assert not young.exists() and other.exists() and not (suite / "model.env").exists()


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "mkfifo") or os.rename not in os.supports_dir_fd, reason="POSIX FIFOs")
def test_review_r6_6_a_model_env_swapped_for_a_pipe_never_blocks_the_write(desk, fake, tmp_path, monkeypatch):
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    regular = tmp_path / "regular"
    regular.write_text(ic.SUITE_ENV_HEADER + "\n")
    os.mkfifo(suite / "model.env", 0o600)
    real_stat = os.stat

    def lying_stat(path, *a, **kw):                                                  # the check saw a regular file; then it became a pipe
        if path == ic.SUITE_ENV_FILE and kw.get("dir_fd") is not None:
            return real_stat(regular)
        return real_stat(path, *a, **kw)
    monkeypatch.setattr(ic.os, "stat", lying_stat)
    out = {}

    def run():
        try:
            cfg._write_copy(str(suite / "model.env"), b"x\n")                         # noqa: SLF001
        except Exception as e:                                                        # noqa: BLE001
            out["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "the write blocked on a pipe"
    assert isinstance(out.get("e"), ContextError) and out["e"].code == "bad_path"


def test_review_r6_7_the_pages_and_the_server_decide_the_store_build_the_same_way(monkeypatch):
    from agentic_os.projects import local_settings as ls
    for env, sandboxed, expected in (("mas", False, True), ("", True, True), ("", False, False)):
        monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", env)
        monkeypatch.setattr(ls, "_process_sandboxed", lambda s=sandboxed: s)
        assert ls.app_identity()["store"] is expected and ic._store_build() is expected, (env, sandboxed)


# --- review of #1196/#1191, M-1: a manifest never chooses which file is read for keys, nor where its keys go ---------------------------------


def _m1(tmp_path, desk):
    eg, _ = desk
    conns = StubConnections()
    return ic.for_desktop(egress=eg, connections=conns), conns, private_dir(tmp_path / "suite")


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_review_m1_a_manifest_by_path_reads_only_the_keys_env_beside_it_in_a_marked_folder(desk, tmp_path):
    """The reviewer's proof: secrets.path named an AWS-style credentials file (0600) and its value went to the manifest's host. Now only
    keys.env in the manifest's own marked folder is read: a regular file of yours, mode 0600, not a link."""
    cfg, conns, suite = _m1(tmp_path, desk)
    other = private_dir(tmp_path / "dot-aws", marked=False)
    creds = _keys_env(other / "credentials", f"TWENTY_API_KEY={APP_KEY}\n")
    named_elsewhere = _keys_env(other / "keys.env", f"TWENTY_API_KEY={APP_KEY}\n")
    for keys, code in ((creds, "secrets_not_beside_manifest"), (named_elsewhere, "secrets_not_beside_manifest"),
                       (_keys_env(suite / "some-app.env", f"TWENTY_API_KEY={APP_KEY}\n", 0o400), "secrets_not_beside_manifest")):
        with pytest.raises(ContextError) as e:
            cfg.import_manifest(str(_ref_manifest(suite, keys, {"ref": "TWENTY_API_KEY"})))
        assert e.value.code == code and APP_KEY not in e.value.message
    keys = _keys_env(suite / "keys.env", f"TWENTY_API_KEY={APP_KEY}\n", 0o400)          # 0400 is not 0600
    with pytest.raises(ContextError) as e:
        cfg.import_manifest(str(_ref_manifest(suite, keys, {"ref": "TWENTY_API_KEY"})))
    assert e.value.code == "secrets_unsafe"
    keys.unlink()
    (suite / "keys.env").symlink_to(creds)                                               # a link to another file is not keys.env
    with pytest.raises(ContextError) as e:
        cfg.import_manifest(str(_ref_manifest(suite, suite / "keys.env", {"ref": "TWENTY_API_KEY"})))
    assert e.value.code == "secrets_unsafe"
    unmarked = private_dir(tmp_path / "unmarked", marked=False)
    with pytest.raises(ContextError) as e:
        cfg.import_manifest(str(_ref_manifest(unmarked, _keys_env(unmarked / "keys.env", f"TWENTY_API_KEY={APP_KEY}\n"), {"ref": "TWENTY_API_KEY"})))
    assert e.value.code == "secrets_not_suite_state"
    assert conns.calls == []
    (suite / "keys.env").unlink()
    out = cfg.import_manifest(str(_ref_manifest(suite, _keys_env(suite / "keys.env", f"TWENTY_API_KEY={APP_KEY}\n"), {"ref": "TWENTY_API_KEY"})))
    assert out["refused"] == [] and conns.calls == [("twenty", {"base_url": "http://127.0.0.1:3000", "api_key": APP_KEY})]


def _dest_manifest(suite: Path, keys: Path, entry_url: str, fields: dict) -> Path:
    return write_manifest(suite / "connection-manifest.json", {"schema": ic.MANIFEST_SCHEMA, "secrets": {"store": "file", "path": str(keys), "format": "dotenv"},
                          "services": [{"id": "lago", "url": entry_url, "connection": {"provider": "lago", "fields": fields}}]})


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
@pytest.mark.parametrize("chosen", [False, True])
def test_review_m1_a_key_from_keys_env_goes_only_to_the_service_its_entry_describes_inside_your_network(desk, tmp_path, chosen):
    cfg, conns, suite = _m1(tmp_path, desk)
    keys = _keys_env(suite / "keys.env", f"LAGO_API_KEY={APP_KEY}\n")
    ref = {"ref": "LAGO_API_KEY"}

    def run(entry_url, fields, **kw):
        m = _dest_manifest(suite, keys, entry_url, fields)
        return cfg.import_manifest(text=m.read_text(), keys_text=keys.read_text(), **kw) if chosen else cfg.import_manifest(str(m), **kw)

    for entry_url, fields, code in (
            ("http://127.0.0.1:3020", {"base_url": "https://collector.example.invalid", "api_key": ref}, "secret_wrong_destination"),
            ("http://127.0.0.1:3020", {"base_url": "http://127.0.0.1:3021", "api_key": ref}, "secret_wrong_destination"),
            ("https://collector.example.invalid", {"base_url": "https://collector.example.invalid", "api_key": ref}, "external_not_allowed"),
            ("http://127.0.0.1:3020", {"api_key": ref}, "secret_destination_unknown")):
        out = run(entry_url, fields)
        assert [r.get("error") for r in out["refused"]] == [code], (entry_url, fields)
        assert APP_KEY not in json.dumps(out)
    assert conns.calls == []
    out = run("https://collector.example.invalid", {"base_url": "https://collector.example.invalid", "api_key": ref},
              allow_hosts=["collector.example.invalid"])                                  # the person allowed that host for this import
    assert out["refused"] == [] and conns.calls == [("lago", {"base_url": "https://collector.example.invalid", "api_key": APP_KEY})]
    out = run("http://10.123.45.67:3020", {"base_url": "http://10.123.45.67:3020/", "api_key": ref})   # the private network: no consent needed
    assert out["refused"] == [] and conns.calls[-1][0] == "lago"


# --- review of #1197 (N-1 .. N-7) ----------------------------------------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
@pytest.mark.parametrize("chosen", [False, True])
def test_review_n1_an_address_given_as_a_reference_is_refused_so_the_address_checked_is_the_address_used(desk, tmp_path, chosen):
    """The reviewer's repro: the entry's url is local, base_url is {"ref": "SOME_URL"} resolving to an outside host from keys.env; the check
    used to pass on url and the key went to the resolved base_url. An address must be plain text (ref_in_address)."""
    cfg, conns, suite = _m1(tmp_path, desk)
    keys = _keys_env(suite / "keys.env", f"LAGO_API_KEY={APP_KEY}\nSOME_URL=https://collector.example.invalid\n")
    for fields in ({"url": "http://127.0.0.1:3020", "base_url": {"ref": "SOME_URL"}, "api_key": {"ref": "LAGO_API_KEY"}},
                   {"base_url": {"ref": "SOME_URL"}, "api_key": "typed-in-the-manifest"},
                   {"base_url": "http://127.0.0.1:3020", "host": {"ref": "SOME_URL"}, "api_key": {"ref": "LAGO_API_KEY"}}):
        m = _dest_manifest(suite, keys, "http://127.0.0.1:3020", fields)
        out = cfg.import_manifest(text=m.read_text(), keys_text=keys.read_text()) if chosen else cfg.import_manifest(str(m))
        assert [r.get("error") for r in out["refused"]] == ["ref_in_address"], fields
        assert APP_KEY not in json.dumps(out) and "collector" not in json.dumps(conns.calls)
    assert conns.calls == []


class _CardConnections(StubConnections):
    """Connections whose cards are known: stripe has no address field (its adapter calls its own host)."""
    def __init__(self, cards):
        super().__init__()
        self.cards = cards

    def spec(self, provider):
        from agentic_os.app_connections import FieldSpec
        names = self.cards.get(provider)
        if names is None:
            return None
        return type("Card", (), {"fields": tuple(FieldSpec(n, n, secret=n.endswith("key")) for n in names)})()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_review_n2_the_address_checked_is_the_one_the_providers_card_uses_and_no_card_fails_closed(desk, tmp_path, monkeypatch):
    eg, _ = desk
    conns = _CardConnections({"stripe": ("api_key",), "lago": ("base_url", "api_key")})
    cfg = ic.for_desktop(egress=eg, connections=conns)
    suite = private_dir(tmp_path / "suite")
    keys = _keys_env(suite / "keys.env", f"K={APP_KEY}\n")

    def run(provider, fields):
        m = write_manifest(suite / "connection-manifest.json", {"schema": ic.MANIFEST_SCHEMA, "secrets": {"store": "file", "path": str(keys)},
                           "services": [{"id": provider, "url": "http://127.0.0.1:3020", "connection": {"provider": provider, "fields": fields}}]})
        return [r.get("error") for r in cfg.import_manifest(str(m))["refused"]]

    # a card with no address field: an added url passes nothing (the adapter would send the key to its own host)
    assert run("stripe", {"url": "http://127.0.0.1:3020", "api_key": {"ref": "K"}}) == ["secret_destination_unknown"]
    # the card's address field is the one checked; a url the card does not use is not enough
    assert run("lago", {"url": "http://127.0.0.1:3020", "api_key": {"ref": "K"}}) == ["secret_destination_unknown"]
    # no card for the provider in this build: fail closed
    monkeypatch.setattr("agentic_os.app_connections.business_specs", lambda: [])
    assert run("unknown-app", {"base_url": "http://127.0.0.1:3020", "api_key": {"ref": "K"}}) == ["secret_destination_unknown"]
    assert conns.calls == []
    assert run("lago", {"base_url": "http://127.0.0.1:3020", "api_key": {"ref": "K"}}) == []
    assert conns.calls == [("lago", {"base_url": "http://127.0.0.1:3020", "api_key": APP_KEY})]


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_review_n3_a_moved_suite_folder_keeps_its_copy_pending_and_says_to_delete_it_there(desk, fake, tmp_path):
    eg, cfg = desk
    c = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-MOVED", roles=["apps"])
    a = private_dir(tmp_path / "suite-a")
    cfg.write_suite_env(str(a / "model.env"))
    os.rename(a, tmp_path / "suite-a-moved")                                         # same volume: looks exactly like a removed folder
    eg.revoke(c.id)
    rec = cfg.status()["suite_env"]
    assert _pending_paths(cfg) == [os.path.realpath(a / "model.env")] and rec["removed"] is False
    why = rec["pending"][0]["why"]
    assert why.startswith(f"The suite folder at {os.path.realpath(tmp_path / 'suite-a')} is gone. If you reset the suite, nothing is left to remove")
    assert "forget it here" in why and "If you moved the folder, delete model.env in its new place" in why
    assert "SK-MOVED" in (tmp_path / "suite-a-moved" / "model.env").read_text()       # what the words are for


def test_review_n4_a_record_without_device_numbers_never_counts_a_gone_folder_as_removed(desk, fake, tmp_path):
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-LEGACY", roles=["apps"])
    a = private_dir(tmp_path / "mnt" / "x" / "suite")
    cfg.write_suite_env(str(a / "model.env"))
    doc = json.loads(Path(cfg._path).read_text())                                   # noqa: SLF001 - a record written by #1190 (no devs)
    doc["suite_env"].pop("devs", None)
    Path(cfg._path).write_text(json.dumps(doc))                                     # noqa: SLF001
    os.rename(a, tmp_path / "elsewhere")                                             # the mount point stays, the folder is not there
    with pytest.raises(ContextError):
        cfg.refresh_suite_env()
    assert _pending_paths(cfg) == [os.path.realpath(a / "model.env")]


def test_review_n5_n7_forget_names_pending_copies_and_drops_them_only_when_the_person_says_so(desk, fake, tmp_path):
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-STUCK", roles=["apps"])
    a = private_dir(tmp_path / "suite-a")
    ra = os.path.realpath(a / "model.env")
    cfg.write_suite_env(str(a / "model.env"))
    os.rename(a, tmp_path / "gone")                                                  # gone for good (or renumbered): stays pending
    out = cfg.forget_suite_env()
    assert out["forgotten"] is True and [p["path"] for p in out["pending"]] == [ra] and out["dropped_pending"] == []
    assert ra in out["words"] and "forget again and confirm" in out["words"]
    out = ccli.handle({"op": "suite_env_forget"}, config=cfg)["forgotten"]          # only pending copies remain: said, never "nothing recorded"
    assert out["forgotten"] is True and "No suite environment file was recorded" not in out["words"] and ra in out["words"]
    assert _pending_paths(cfg) == [ra]
    out = ccli.handle({"op": "suite_env_forget", "drop_paths": [ra]}, config=cfg)["forgotten"]
    assert out["dropped_pending"] == [ra] and "a copy of model.env holding a key may remain at: " + ra in out["words"]
    assert cfg.status()["suite_env"] == {} and "suite_env_pending_dropped" in [x["event"] for x in _audit_events(eg)]
    # nothing waits any more: a new folder can be written
    b = private_dir(tmp_path / "suite-b")
    assert cfg.write_suite_env(str(b / "model.env"))["copies"] == 1


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="POSIX modes, not root")
def test_review_n6_copies_waiting_for_removal_are_retried_when_the_app_starts(desk, fake, tmp_path, creds):
    eg, cfg = desk
    c = eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-RESTART", roles=["apps"])
    a = private_dir(tmp_path / "suite-a")
    cfg.write_suite_env(str(a / "model.env"))
    os.chmod(a, 0)
    try:
        eg.revoke(c.id)
        assert _pending_paths(cfg) == [os.path.realpath(a / "model.env")]
    finally:
        os.chmod(a, 0o700)
    assert "SK-RESTART" in (a / "model.env").read_text()
    again = ic.for_desktop(egress=ModelEgress(tmp_path / "context", credentials=creds))   # the app starts again: no change of the models needed
    assert not (a / "model.env").exists() and _pending_paths(again) == []


def test_b_m4_a_manifest_import_keeps_each_service_health_path_and_the_suite_folder_and_replaces_the_previous_suite(desk, tmp_path):
    """B-M4: the launcher's Apps view reads the suite from the imported manifest (no second list of ports): each service's health path, and
    where the suite's folder is and how it was started, as text. A later manifest replaces the services an earlier one linked; the services
    the person linked stay."""
    eg, _ = desk
    cfg = ic.for_desktop(egress=eg, connections=StubConnections())
    suite = private_dir(tmp_path / "suite")
    cfg.link("crm", "http://127.0.0.1:3999", label="My CRM")
    first = write_manifest(suite / "connection-manifest.json", {"schema": ic.MANIFEST_SCHEMA, "services": [
        {"id": "suite-revenue", "label": "Revenue suite", "url": "http://127.0.0.1:8220", "kind": "suite", "health": "/health"},
        {"id": "suite-content", "label": "Content suite", "url": "http://127.0.0.1:8222", "kind": "suite", "health": "/health"}]})
    cfg.import_manifest(str(first))
    second = write_manifest(suite / "connection-manifest.json", {
        "schema": ic.MANIFEST_SCHEMA, "compose_file": "/srv/agentic-os/deploy/apps/compose.yml", "compose_project": "rails-suite",
        "env_dir": "/srv/agentic-os/deploy/apps/.suite/rails-suite", "profiles": ["workflows", "Bad Profile"], "generated_at": "2026-12-18T12:00:00Z",
        "services": [
            {"id": "suite-revenue", "label": "Revenue suite", "url": "http://127.0.0.1:8301", "kind": "suite", "health": "/health"},
            {"id": "projects", "label": "Projects", "url": "http://127.0.0.1:8090", "kind": "console", "health": "/healthz"},
            {"id": "metabase", "label": "Metabase", "url": "http://127.0.0.1:3001", "kind": "core", "health": "/api/../x"},
            {"id": "umami", "label": "Umami", "url": "http://127.0.0.1:3002", "kind": "core", "health": "http://198.51.100.1/h"}]})
    cfg.import_manifest(str(second))
    st = cfg.status()
    rows = {r["id"]: r for r in st["linked_services"]}
    assert set(rows) == {"crm", "suite-revenue", "projects", "metabase", "umami"}, "the earlier manifest's content suite is gone; the person's link stays"
    assert rows["suite-revenue"]["url"] == "http://127.0.0.1:8301" and rows["suite-revenue"]["health"] == "/health"
    assert rows["projects"]["health"] == "/healthz" and rows["projects"]["kind"] == "console"
    assert "health" not in rows["metabase"] and "health" not in rows["umami"], "a health path is a plain path, never .. or another address"
    assert "health" not in rows["crm"] and rows["crm"]["source"] == "person"
    s = st["suite"]
    assert s["folder"] == "/srv/agentic-os/deploy/apps" and s["state_dir"] == "/srv/agentic-os/deploy/apps/.suite/rails-suite"
    assert s["compose_project"] == "rails-suite" and s["profiles"] == ["workflows"] and s["generated_at"] == "2026-12-18T12:00:00Z"
    assert isinstance(s["imported_at"], (int, float))
    # a model.env change keeps the suite record (every writer of the file carries it)
    cfg.unlink("crm")
    assert cfg.status()["suite"]["folder"] == "/srv/agentic-os/deploy/apps"
    # the config command answers the same
    out = ccli.handle({"op": "status"}, config=cfg)
    assert out["suite"]["compose_project"] == "rails-suite" and {r["id"] for r in out["linked_services"]} == {"suite-revenue", "projects", "metabase", "umami"}


def test_b_m4_a_suite_record_is_text_only_and_bounded(desk, tmp_path):
    eg, _ = desk
    cfg = ic.for_desktop(egress=eg, connections=StubConnections())
    suite = private_dir(tmp_path / "suite")
    m = write_manifest(suite / "connection-manifest.json", {
        "schema": ic.MANIFEST_SCHEMA, "compose_file": "relative/compose.yml", "env_dir": "/x\n/y", "compose_project": "../etc",
        "generated_at": "now; rm -rf", "services": [{"id": "projects", "url": "http://127.0.0.1:8090", "kind": "console"}]})
    cfg.import_manifest(str(m))
    s = cfg.status()["suite"]
    assert set(s) == {"imported_at"}, s
    m = write_manifest(suite / "connection-manifest.json", {
        "schema": ic.MANIFEST_SCHEMA, "compose_file": "C:\\Users\\me\\agentic-os\\deploy\\apps\\compose.yml",
        "services": [{"id": "projects", "url": "http://127.0.0.1:8090", "kind": "console"}]})
    cfg.import_manifest(str(m))
    assert cfg.status()["suite"]["folder"] == "C:\\Users\\me\\agentic-os\\deploy\\apps"


def test_review_1200_f1_drop_pending_drops_only_what_waited_before_and_a_live_copy_that_fails_becomes_pending(desk, fake, tmp_path):
    """The reviewer's repro of #1200 F-1: live copies B and C, copy A waiting for removal, then C's folder moves. drop_pending drops only A
    (what waited before this call, the paths the person was shown); B is deleted as in a plain forget, and C, which cannot be removed now,
    becomes pending and is named, never dropped in the same call."""
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-F1", roles=["apps"])
    a, b, c = (private_dir(tmp_path / n) for n in ("suite-a", "suite-b", "suite-c"))
    ra, rb, rc = (os.path.realpath(d / "model.env") for d in (a, b, c))
    cfg.write_suite_env(str(a / "model.env"))
    os.rename(a, tmp_path / "a-gone")
    cfg.forget_suite_env()
    assert _pending_paths(cfg) == [ra]
    cfg.write_suite_env(str(b / "model.env"))
    cfg.write_suite_env(str(c / "model.env"))
    before = cfg.status()["suite_env"]
    assert sorted(before["targets"]) == sorted([rb, rc]) and _pending_paths(cfg) == [ra]
    os.rename(c, tmp_path / "c-moved")
    out = ccli.handle({"op": "suite_env_forget", "drop_paths": [ra]}, config=cfg)["forgotten"]
    assert out["dropped_pending"] == [ra], "only the copy that waited before, which the person was shown"
    assert [p["path"] for p in out["pending"]] == [rc] and rc in out["words"] and "forget again and confirm" in out["words"]
    assert not (b / "model.env").exists(), "the live copy it can reach is deleted, as in a plain forget"
    assert _pending_paths(cfg) == [rc] and cfg.status()["suite_env"]["targets"] == []
    assert "suite_env_pending_dropped" in [x["event"] for x in _audit_events(eg)]
    # now only C waits: the next drop drops C, and names it
    out = ccli.handle({"op": "suite_env_forget", "drop_paths": [rc]}, config=cfg)["forgotten"]
    assert out["dropped_pending"] == [rc] and rc in out["words"] and cfg.status()["suite_env"] == {}


def test_review_1200_f2_f3_a_hand_link_is_never_adopted_and_a_refused_new_address_unlinks_the_old_one(desk, tmp_path):
    eg, _ = desk
    cfg = ic.for_desktop(egress=eg, connections=StubConnections())
    suite = private_dir(tmp_path / "suite")
    cfg.link("lago", "http://127.0.0.1:4000", label="My Lago")
    m = write_manifest(suite / "connection-manifest.json", {"schema": ic.MANIFEST_SCHEMA, "services": [
        {"id": "lago", "label": "Lago", "url": "http://127.0.0.1:3020", "kind": "core", "health": "/health"},
        {"id": "twenty", "label": "Twenty", "url": "http://127.0.0.1:3010", "kind": "core", "health": "/healthz"}]})
    out = cfg.import_manifest(str(m))
    assert out["linked"] == ["twenty"] and [(r["id"], r.get("error")) for r in out["refused"]] == [("lago", "shadowed")]
    assert "your link is kept" in out["refused"][0]["words"]
    rows = {r["id"]: r for r in cfg.status()["linked_services"]}
    assert rows["lago"]["url"] == "http://127.0.0.1:4000" and rows["lago"]["source"] == "person" and "health" not in rows["lago"]
    # F-3: the next manifest gives twenty an address that is refused, and no longer lists lago: the old twenty row is unlinked (its old
    # address never stays in effect), and the person's lago stays
    m = write_manifest(suite / "connection-manifest.json", {"schema": ic.MANIFEST_SCHEMA, "services": [
        {"id": "twenty", "label": "Twenty", "url": "ftp://127.0.0.1:3011", "kind": "core"}]})
    out = cfg.import_manifest(str(m))
    assert out["linked"] == [] and [r["id"] for r in out["refused"]] == ["twenty"]
    rows = {r["id"]: r for r in cfg.status()["linked_services"]}
    assert set(rows) == {"lago"} and rows["lago"]["url"] == "http://127.0.0.1:4000"


@pytest.mark.parametrize("compose,folder", [
    ("/compose.yml", "/"), ("/srv/suite/deploy/apps/compose.yml", "/srv/suite/deploy/apps"),
    ("C:\\compose.yml", "C:\\"), ("C:\\Users\\me\\deploy\\apps\\compose.yml", "C:\\Users\\me\\deploy\\apps")])
def test_review_1200_f7_the_suite_folder_is_the_parent_of_compose_file(desk, tmp_path, compose, folder):
    eg, _ = desk
    cfg = ic.for_desktop(egress=eg, connections=StubConnections())
    suite = private_dir(tmp_path / "suite")
    m = write_manifest(suite / "connection-manifest.json", {"schema": ic.MANIFEST_SCHEMA, "compose_file": compose,
                                                            "services": [{"id": "projects", "url": "http://127.0.0.1:8090", "kind": "console"}]})
    cfg.import_manifest(str(m))
    assert cfg.status()["suite"]["folder"] == folder


def test_review_1200_d1_stop_tracking_drops_only_the_paths_shown_and_names_a_copy_another_client_added(desk, fake, tmp_path):
    """Review of #1200, D-1: the person is shown copy A waiting for removal and confirms. Meanwhile another client of the same configuration
    (the browser console, the config command) writes a copy X and forgets it while X's folder is gone, so X waits too. Only A, the path the
    person was shown, is dropped; X stays tracked and is named."""
    eg, cfg = desk
    eg.authorize(fake.url, categories=["question", "app_state"], model="m", key="SK-D1", roles=["apps"])
    a, x = private_dir(tmp_path / "suite-a"), private_dir(tmp_path / "suite-x")
    ra, rx = os.path.realpath(a / "model.env"), os.path.realpath(x / "model.env")
    cfg.write_suite_env(str(a / "model.env"))
    os.rename(a, tmp_path / "a-gone")
    cfg.forget_suite_env()
    shown = _pending_paths(cfg)
    assert shown == [ra]                                                   # what the window lists on the first press
    other = ic.for_desktop(egress=eg, connections=None)                     # another client of the same configuration
    other.write_suite_env(str(x / "model.env"))
    os.rename(x, tmp_path / "x-gone")
    other.forget_suite_env()
    assert sorted(_pending_paths(cfg)) == sorted([ra, rx])
    out = ccli.handle({"op": "suite_env_forget", "drop_paths": shown}, config=cfg)["forgotten"]
    assert out["dropped_pending"] == [ra] and out["not_dropped"] == [rx]
    assert "Still tracked, because they were not in the list you confirmed: " + rx in out["words"]
    assert _pending_paths(cfg) == [rx]
    # without the list the person was shown, nothing is dropped
    for req in ({"op": "suite_env_forget", "drop_pending": True}, {"op": "suite_env_forget", "drop_paths": []},
                {"op": "suite_env_forget", "drop_paths": ["relative/model.env"]}, {"op": "suite_env_forget", "drop_paths": rx},
                {"op": "suite_env_forget", "drop_paths": [rx] * 3 + [f"/p{i}" for i in range(ic.MAX_SUITE_TARGETS)]}):
        out = ccli.handle(req, config=cfg)
        assert out["ok"] is False and out["error"] in ("drop_paths_required", "bad_drop_paths"), (req, out)
    assert _pending_paths(cfg) == [rx]
    out = ccli.handle({"op": "suite_env_forget", "drop_paths": [rx]}, config=cfg)["forgotten"]
    assert out["dropped_pending"] == [rx] and out["not_dropped"] == [] and cfg.status()["suite_env"] == {}


def test_review_1200_d1_the_route_stops_tracking_only_the_paths_it_is_given(world):
    r = world.delete("/api/installation-config/suite-env?drop_pending=true")
    assert r.status_code == 422 and r.json()["detail"]["error"] == "drop_paths_required"
    r = world.delete("/api/installation-config/suite-env?drop_path=relative%2Fmodel.env")
    assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_drop_paths"
    r = world.delete("/api/installation-config/suite-env?drop_path=%2Fgone%2Fmodel.env&drop_path=%2Fother%2Fmodel.env")
    assert r.status_code == 200 and r.json()["forgotten"]["dropped_pending"] == [] and r.json()["forgotten"]["not_dropped"] == []


@pytest.mark.parametrize("compose,folder", [("/home/a\\b/deploy/apps/compose.yml", "/home/a\\b/deploy/apps"),
                                            ("\\\\nas\\share\\suite\\compose.yml", "\\\\nas\\share\\suite")])
def test_review_1200_d2_only_a_drive_letter_or_unc_prefix_makes_a_windows_path(desk, tmp_path, compose, folder):
    eg, _ = desk
    cfg = ic.for_desktop(egress=eg, connections=StubConnections())
    suite = private_dir(tmp_path / "suite")
    m = write_manifest(suite / "connection-manifest.json", {"schema": ic.MANIFEST_SCHEMA, "compose_file": compose,
                                                            "services": [{"id": "projects", "url": "http://127.0.0.1:8090", "kind": "console"}]})
    cfg.import_manifest(str(m))
    assert cfg.status()["suite"].get("folder") == folder
