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

_MODEL_NAMES = llm_env.all_names() + ("REDEVOPS_LLM_SETTINGS_FILE", "REDEVOPS_LLM_IN_BOUNDARY_HOSTS", "REDEVOPS_PRIVACY_MODE", "MISSION_PLANNER_THINKING")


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
    clean_env.setattr(ModelEgress, "_listeners", [])
    clean_env.setattr(ic, "_WATCHED", {})
    eg = ModelEgress(tmp_path / "context", credentials=creds)
    cfg = ic.for_desktop(egress=eg)
    return eg, cfg


def private_dir(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)
    return p


def no_key_on_disk(root: Path, *keys: str) -> bool:
    for p in root.rglob("*"):
        if p.is_file() and "credentials" not in p.parts and not p.name.endswith(".env"):
            text = p.read_bytes().decode("utf-8", "replace")
            if any(k in text for k in keys):
                return False
    return True


# ------------------------------------------------------------------------------------------------------ one set of names
def test_the_canonical_names_win_and_the_aliases_still_count(clean_env):
    assert llm_env.read({}) == llm_env.ModelEnv()
    old = llm_env.read({"OPENAI_API_KEY": "k1", "SIDEKICK_MODEL_BASE_URL": "http://127.0.0.1:1", "RDO_LLM_MODEL": "m1"})
    assert (old.base_url, old.model, old.api_key, old.api_key_from) == ("http://127.0.0.1:1", "m1", "k1", "OPENAI_API_KEY")
    new = llm_env.read({"OPENAI_API_KEY": "k1", "REDEVOPS_LLM_API_KEY": "k2", "REDEVOPS_LLM_BASE_URL": "http://127.0.0.1:2",
                        "SIDEKICK_MODEL_BASE_URL": "http://127.0.0.1:1"})
    assert (new.base_url, new.api_key, new.base_url_from) == ("http://127.0.0.1:2", "k2", "REDEVOPS_LLM_BASE_URL")
    mine = llm_env.read({"REDEVOPS_LLM_BASE_URL": "http://127.0.0.1:2", "SIDEKICK_MODEL_BASE_URL": "http://127.0.0.1:1"},
                        prefer=("SIDEKICK_MODEL_BASE_URL",))
    assert mine.base_url == "http://127.0.0.1:1"
    assert llm_env.read({"OPENAI_API_KEY": "EMPTY"}).api_key == "" and llm_env.read({"OPENAI_API_KEY": "EMPTY"}).api_key_from == ""


def test_the_generated_environment_sets_every_alias():
    env = llm_env.suite_environment(base_url="http://127.0.0.1:8000", model="m", api_key="k", allow_external=False)
    for n in llm_env.BASE_URL_ALIASES + (llm_env.BASE_URL,):
        assert env[n] == "http://127.0.0.1:8000"
    for n in llm_env.API_KEY_ALIASES + (llm_env.API_KEY,):
        assert env[n] == "k"
    assert env[llm_env.ALLOW_EXTERNAL] == "" and set(env) == set(llm_env.all_names())
    assert llm_env.suite_environment(base_url="https://x.example.invalid", model="m", allow_external=True)[llm_env.ALLOW_EXTERNAL] == "https://x.example.invalid"


def test_the_launcher_passes_every_name_to_the_sidecar():
    names = (Path(__file__).resolve().parents[1] / "deploy" / "launcher" / "src-tauri" / "src" / "runtime_env_names.txt").read_text().split()
    assert set(llm_env.all_names()) <= set(names)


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
    assert "REDEVOPS_LLM_BASE_URL=\n" in text and stat.S_IMODE(os.stat(suite / "model.env").st_mode) == 0o600
    ic.watch(cfg)
    a = eg.authorize(fake.url, categories=["question", "app_state"], model="fake-a", key=KEY, roles=["apps"])
    text = (suite / "model.env").read_text()                                   # rewritten by the change, nobody asked again
    assert f"REDEVOPS_LLM_BASE_URL={fake.url}\n" in text and f"REDEVOPS_LLM_API_KEY={KEY}\n" in text and f"REDEVOPS_LLM_KEY={KEY}\n" in text
    assert "REDEVOPS_LLM_MODEL=fake-a\n" in text and "REDEVOPS_LLM_ALLOW_EXTERNAL=\n" in text
    assert no_key_on_disk(tmp_path, KEY)                                       # only the credential store and the env file hold it
    eg.revoke(a.id)
    assert "REDEVOPS_LLM_BASE_URL=\n" in (suite / "model.env").read_text() and KEY not in (suite / "model.env").read_text()


def test_an_endpoint_not_allowed_the_apps_records_is_not_given_to_the_suite(desk, fake, tmp_path):
    eg, cfg = desk
    suite = private_dir(tmp_path / "suite")
    eg.authorize(fake.url, categories=["question"], model="fake-a", key=KEY)
    cfg.write_suite_env(str(suite / "model.env"))
    assert "REDEVOPS_LLM_BASE_URL=\n" in (suite / "model.env").read_text() and KEY not in (suite / "model.env").read_text()


def test_an_outside_endpoint_reaches_the_suite_only_with_the_persons_consent_named(tmp_path, clean_env, creds, fake):
    clean_env.setattr(ModelEgress, "_listeners", [])
    eg = ModelEgress(tmp_path / "context", credentials=creds, in_boundary=lambda u: False)        # the address counts as outside
    with pytest.raises(ContextError):
        eg.authorize(fake.url, categories=["app_state"], model="fake-a")
    eg.authorize(fake.url, categories=["app_state"], model="fake-a", allow_external=True, key=KEY)
    cfg = ic.InstallationConfig(egress=eg, state_dir=str(private_dir(tmp_path / "state")))
    env = cfg.suite_environment()
    assert env[llm_env.ALLOW_EXTERNAL] == fake.url and env[llm_env.BASE_URL] == fake.url


@pytest.mark.parametrize("make,code", [
    (lambda d: "relative/model.env", "bad_path"),
    (lambda d: str(d / "model.txt"), "bad_path"),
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
    assert out["suite_env"]["path"] == str(suite / "model.env") and (suite / "model.env").exists()
    assert APP_KEY not in json.dumps(out) and APP_KEY not in json.dumps(cfg.status())
    assert {s["source"] for s in cfg.linked_services()} == {"manifest"}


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
    assert (st.source, st.base_url, st.model, st.key_ref) == ("installation", fake.url, "fake-b", llm_settings.INSTALLATION_REF)
    assert KEY not in repr(st)
    assert llm.governed_text("draft a reply to the customer", classifications=(DC.CUSTOMER_CONFIDENTIAL,)) == "drafted by the fake model"
    assert fake.chats[-1][2] == "Bearer " + KEY and json.loads(fake.chats[-1][3])["model"] == "fake-b"


def test_the_environment_still_wins_over_the_store(desk, fake, clean_env):
    from agentic_os.app import llm_settings
    eg, _ = desk
    eg.authorize(fake.url, categories=["app_state"], model="fake-b", key=KEY, roles=["apps"])
    clean_env.setenv("REDEVOPS_LLM_BASE_URL", "http://127.0.0.1:9")
    clean_env.setenv("OPENAI_API_KEY", "sk-env-alias")
    st = llm_settings.load_llm_settings()
    assert st.source == "env" and st.base_url == "http://127.0.0.1:9" and llm_settings.llm_api_key(st) == "sk-env-alias"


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
def test_the_hosted_sidekick_reads_its_names_first_then_the_canonical_ones(clean_env):
    from agentic_os.sidekick_assistant import sidekick_model_from_env
    assert sidekick_model_from_env({}) is None
    m = sidekick_model_from_env({"REDEVOPS_LLM_BASE_URL": "http://127.0.0.1:2", "REDEVOPS_LLM_MODEL": "c", "REDEVOPS_LLM_API_KEY": "k"})
    assert m is not None
    m2 = sidekick_model_from_env({"REDEVOPS_LLM_BASE_URL": "http://127.0.0.1:2", "SIDEKICK_MODEL_BASE_URL": "http://127.0.0.1:3"})
    assert "127.0.0.1:3" in json.dumps(vars(m2), default=str)


def test_the_mission_planner_and_bootstrap_read_the_canonical_names_and_the_store(desk, fake, clean_env):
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
    choice = resolve_llm(pair_detect=lambda: None)
    assert choice.source == "installation" and choice.base_url == fake.url and choice.api_key_env == ""
    clean_env.setenv("REDEVOPS_LLM_BASE_URL", "http://127.0.0.1:7/v1")
    clean_env.setenv("REDEVOPS_LLM_API_KEY", "k")
    planner = models.OpenAICompatModel.from_env()
    assert planner.base_url == "http://127.0.0.1:7/v1" and planner.api_key == "k"
    env_choice = resolve_llm({"REDEVOPS_LLM_BASE_URL": "http://127.0.0.1:7", "REDEVOPS_LLM_API_KEY": "k"})
    assert env_choice.source == "user_creds" and env_choice.api_key_env == "REDEVOPS_LLM_API_KEY"


# ------------------------------------------------------------------------------------------------------ TF-1: Summary says what is set up
@pytest.fixture
def world(tmp_path, monkeypatch, creds, clean_env):
    import agentic_os.projects_api as pa
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    monkeypatch.setattr(ModelEgress, "_listeners", [])
    monkeypatch.setattr(ic, "_WATCHED", {})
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
    assert ov["runtime"]["models"][0]["name"] == "fake-a" and ov["runtime"]["models"][0]["detail"] == "In use"
    assert ov["runtime"]["models"][0]["role"] == "primary" and ov["runtime"]["models"][0]["state"] == "ok"
    assert [x["provider"] for x in ov["apps"]] == ["twenty"] and ov["runtime"]["apps"] == [{"name": "Twenty CRM", "state": "ok"}]
    view = world.get("/api/installation-config").json()
    assert view["models"]["serving"] == a["id"] and [c["provider"] for c in view["connections"] if c["connected"]] == ["twenty"]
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
