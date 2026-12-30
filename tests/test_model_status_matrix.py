"""B8-01 + S8: one model status for every display, and a saved key kept on Confirm again.

Before: every screen derived "In use", "answers your questions", "Primary" and the setup step's "Done" from the routing decision alone, which never
looks at the key. With a keyed model selected and the credential store closed (a locked keychain, a cancelled or denied prompt) or the key
missing, they all claimed a model that could not answer. And Confirm again (re-authorizing the same address and model) with the store closed
dropped the saved key without a word.

Now one calculation (``ModelEgress.key_state`` / ``ModelEgress.model_status``) feeds every surface: GET /api/model-egress, the launcher's
``model`` status, InstallationConfig.status, Your stack (runtime_models), the device check's llm row, InstallationConfig.choice's words, the
Sidekick words, the state connected agents see, and the suite's words. "Selected" is configuration; whether it can answer now is the key state.
A closed store (locked, cancelled, denied, a different key) is "inaccessible" and never "missing", nor the reverse. Re-authorizing keeps the
saved key's reference (the same id) unless a new key replaces it or ``forget_key`` removes it, and after the store opens the same endpoint
answers with the same key, never entered again.

Every model server here is a real local HTTP server on 127.0.0.1 that this test starts; no key, real or stand-in, is ever printed.
"""
from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_os import desktop_credentials as dc
from agentic_os import desktop_model_cli as cli
from agentic_os import installation_config as ic
from agentic_os import projects_api as pa
from agentic_os.mission import bootstrap as boot
from agentic_os.model_egress import KEY_STATES, NEEDS_CONSENT, ModelEgress, credential_name
from agentic_os.user_context.model import ContextError

KEY = "sk-test-B801-matrix-key-0001"
STORE_KEY = bytes(range(1, 33))
OTHER_KEY = bytes(range(50, 82))
ENV_NAME = "B801_MATRIX_MODEL_KEY"
CATS = ["question", "knowledge", "app_state"]
ROLES = ["sidekick", "apps", "planner"]

#: What the launcher's keychain read says for each way the store stays closed (macOS words, deploy/launcher/src-tauri/src/credentials_key.rs).
#: The sidecar is handed no key in each case, so it sees one state: inaccessible.
CLOSED = {"locked": "The credential key could not be read (the Keychain is locked).",
          "cancelled": "The credential key could not be read (the Keychain prompt was cancelled).",
          "denied": "The credential key could not be read (the Keychain refused this copy of the app access to the item)."}


class Srv:
    """An OpenAI-compatible server that answers only with KEY (when ``need_key``); records each chat request's Authorization header."""

    def __init__(self, need_key: bool = True):
        self.auth: list = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _ok(self):
                return not need_key or self.headers.get("Authorization") == "Bearer " + KEY

            def do_GET(self):
                if not self._ok():
                    return self._send(401, {"error": "key"})
                self._send(200, {"object": "list", "data": [{"id": "m", "object": "model"}]})

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length", 0)))
                outer.auth.append(self.headers.get("Authorization", ""))
                if not self._ok():
                    return self._send(401, {"error": "key"})
                self._send(200, {"choices": [{"message": {"content": "ready"}, "finish_reason": "stop"}]})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def srv():
    s = Srv()
    yield s
    s.close()


@pytest.fixture
def quiet(monkeypatch, tmp_path):
    """No listener writes anything of the person running the tests, and no model variable of theirs is read."""
    monkeypatch.setattr(ModelEgress, "_listeners", [])
    monkeypatch.setattr(ic, "on_models_changed", lambda eg: None)
    for n in ("SIDEKICK_MODEL_BASE_URL", "REDEVOPS_LLM_BASE_URL", ENV_NAME):
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path


def _record(key: bytes) -> bytes:
    """The one stdin line the launcher hands the sidecar when the OS store gave the key (agentic_os/desktop_credentials.py feed)."""
    return json.dumps({"credentials_key": base64.urlsafe_b64encode(key).decode().rstrip("="), "credentials_store": "macos-keychain"}).encode()


def _open(root: Path, key: bytes = STORE_KEY) -> dc.DesktopCredentials:
    c = dc.DesktopCredentials(str(root))
    c.expect_launcher()
    assert c.open(key, "macos-keychain")
    return c


def _closed(root: Path) -> dc.DesktopCredentials:
    """A desktop sidecar whose launcher could not read the store's key (locked, cancelled, denied): nothing was handed over."""
    c = dc.DesktopCredentials(str(root))
    c.expect_launcher()
    return c


# ── the states ───────────────────────────────────────────────────────────────────────────────────────────────────────────
STATES = ["none_needed", "none_needed_store_closed", "readable", "inaccessible_locked", "inaccessible_cancelled", "inaccessible_denied",
          "inaccessible_key_mismatch", "missing_item", "missing_env", "needs_consent"]
#: state -> (key, usable, problem, answering is the endpoint)
EXPECT = {"none_needed": ("none_needed", True, None, True), "none_needed_store_closed": ("none_needed", True, None, True),
          "readable": ("readable", True, None, True),
          **{f"inaccessible_{w}": ("inaccessible", False, "key_inaccessible", False) for w in ("locked", "cancelled", "denied", "key_mismatch")},
          "missing_item": ("missing", False, "key_missing", False), "missing_env": ("missing", False, "key_missing", False),
          "needs_consent": ("none_needed", False, "needs_consent", False)}


def make_state(state: str, root: Path, url: str, environ=None):
    """(egress, keychain_problem) for ``state``: the endpoint saved as the person saves it, then read as the sidecar reads it."""
    ctx, store = root / "context", root / "credentials"
    environ = {} if environ is None else environ
    if state.startswith("none_needed"):
        ModelEgress(ctx, credentials=_open(store), environ=environ).authorize(url, categories=CATS, model="m", roles=ROLES)
        reader = _closed(store) if state.endswith("closed") else _open(store)
        return ModelEgress(ctx, credentials=reader, environ=environ), ""
    if state == "missing_env":
        # saved while the variable was set; this run's environment does not have it (the person removed it, or started the app elsewhere)
        ModelEgress(ctx, credentials=_open(store), environ={**environ, ENV_NAME: "set-when-saved"}).authorize(
            url, categories=CATS, model="m", roles=ROLES, key_env=ENV_NAME)
        return ModelEgress(ctx, credentials=_open(store), environ=environ), ""
    if state == "needs_consent":
        ModelEgress(ctx, credentials=_open(store), environ=environ, in_boundary=lambda u: True).authorize("http://10.20.30.40:8000",
                                                                                                         categories=CATS, model="m", roles=ROLES)
        return ModelEgress(ctx, credentials=_open(store), environ=environ, in_boundary=lambda u: False), ""
    saver = _open(store)
    a = ModelEgress(ctx, credentials=saver, environ=environ).authorize(url, categories=CATS, model="m", roles=ROLES, key=KEY)
    if state == "readable":
        return ModelEgress(ctx, credentials=_open(store), environ=environ), ""
    if state == "missing_item":
        saver.delete(credential_name(a.id))                          # the record still says a key is kept; the open store has none
        return ModelEgress(ctx, credentials=_open(store), environ=environ), ""
    if state == "inaccessible_key_mismatch":
        other = dc.DesktopCredentials(str(store))
        other.expect_launcher()
        assert not other.open(OTHER_KEY, "macos-keychain")           # a different key: the store stays closed
        return ModelEgress(ctx, credentials=other, environ=environ), ""
    return ModelEgress(ctx, credentials=_closed(store), environ=environ), CLOSED[state.split("_", 1)[1]]


def _text(obj) -> str:
    return json.dumps(obj, ensure_ascii=False) if not isinstance(obj, str) else obj


def _truthful(state: str, *texts) -> None:
    """No display says "In use" or claims a model answers; inaccessible is never called missing, nor the reverse: they share no words (N3).
    The store's remedy after words about the saved key is worded for reading it (C1)."""
    blob = " ".join(_text(t) for t in texts)
    assert "In use" not in blob and "answers your questions" not in blob and "answered through" not in blob
    if state.startswith("inaccessible"):
        # the store note (``credentials``: whether a NEW key can be kept) keeps "To keep a key:"; every word about the saved key reads it
        about_saved = " ".join(_text({k: v for k, v in t.items() if k != "credentials"} if isinstance(t, dict) else t) for t in texts)
        assert "To keep a key:" not in about_saved, about_saved
        assert "missing" not in blob and "enter it again" not in blob and "Enter the key again" not in blob, blob
    if state.startswith("missing"):
        assert "credential store is not open" not in blob and "cannot be read" not in blob and "Start & open" not in blob, blob


@pytest.mark.parametrize("state", STATES)
def test_every_surface_says_the_same_true_status(state, quiet, srv, monkeypatch):
    eg, problem_words = make_state(state, quiet, srv.url)
    key, usable, problem, answering = EXPECT[state]
    a = eg.list()[0]

    # the one calculation
    assert eg.key_state(a) == key and key in KEY_STATES
    st = eg.model_status("sidekick")
    e = st["endpoints"][a.id]
    assert (e["key"], e["usable"], e["problem"]) == (key, usable, problem)
    assert st["answering"] == (a.id if answering else None) and st["problem"] == problem
    assert st["selected"] == (None if state == "needs_consent" else a.id) and e["selected"] is (state != "needs_consent")
    assert isinstance(st["words"], str) and st["words"]
    if problem == "key_inaccessible":
        assert st["remedy"] and st["words"].endswith(st["remedy"]) and "cannot answer now: its key cannot be read" in st["words"]
        assert "It is kept: nothing needs to be entered again." in e["problem_words"]
        if state != "inaccessible_key_mismatch":                       # C1: this platform's remedy, worded for reading the saved key
            from agentic_os.desktop_credentials import unavailable_remedy
            from agentic_os.model_egress import reading_remedy
            assert st["remedy"] == reading_remedy(unavailable_remedy()) and not st["remedy"].startswith("To keep a key:"), st["remedy"]
    elif state == "missing_item":
        # C2: the words end with the remedy, so a screen that adds the remedy when the words lack it says it once
        assert st["words"].endswith("is selected, but its key is missing. Enter the key again in Settings › Models.")
        assert st["remedy"] == "Enter the key again in Settings › Models." and st["remedy"] in st["words"]
        assert st["words"].count("again in Settings › Models") == 1
    elif state == "missing_env":
        assert st["words"].endswith(f"is selected, but its key is missing: the variable {ENV_NAME} is not set for this app.")
    elif usable:
        assert st["words"] == f"Your questions go to {srv.url} (m)." and st["remedy"] is None

    # GET /api/model-egress and the launcher's Model view: the same fields (endpoint_views + status_fields)
    view = cli.handle({"op": "status"}, egress=eg, credentials=eg.credentials)
    assert view["ok"] is True and view["serving"] == st["selected"] and view["selected"] == st["selected"]
    assert view["answering"] == st["answering"] and view["selected_problem"] == problem and view["selected_words"] == st["words"]
    assert view["selected_remedy"] == st["remedy"]
    row = view["endpoints"][0]
    assert {k: row[k] for k in ("selected", "key", "usable", "problem", "problem_words")} == e
    assert row["in_use"] is row["serves_questions"] is bool(answering)     # an older reader never shows "in use" for an unusable endpoint
    if problem == "needs_consent":                                    # what the launcher's row shows for it (N1, deploy/launcher/ui/app.js)
        assert row["needs_consent"] is True and row["problem_words"] == NEEDS_CONSENT and row["selected"] is False
    assert KEY not in json.dumps(view)

    # InstallationConfig.status (GET /api/installation-config) and its per-role problems
    cfg = ic.InstallationConfig(egress=eg, state_dir=str(quiet / "state"))
    status = cfg.status()
    assert status["models"]["serving"] == st["selected"] and status["models"]["answering"] == st["answering"]
    assert {k: status["models"]["endpoints"][0][k] for k in e} == e
    side = status["models"]["problems"].get("sidekick")
    if problem == "key_inaccessible":
        assert "cannot be read now (the app's credential store is not open)" in side and "nothing needs to be entered again" in side
    elif state == "missing_item":
        assert "is missing" in side and "Enter it again in Settings › Models" in side
    elif problem == "needs_consent":
        assert "needs your confirmation again" in side
    else:
        assert side is None                                          # usable, or an unset variable the reader still sends without (unchanged)

    # Summary / Your stack, and the state a connected agent sees (projects.get_status)
    rows = ic.runtime_models(eg)
    # N2: a row that is not selected never gets "warn", which a screen shows as "Selected · cannot answer now"
    want = {True: ("ok", "Selected")}.get(usable) or (("mut", "Not used: it needs your confirmation again in Settings › Models")
                                                     if problem == "needs_consent" else ("warn", None))
    assert rows[0]["state"] == want[0]
    if want[1]:
        assert rows[0]["detail"] == want[1]
    else:
        assert rows[0]["detail"].startswith("Selected, but it cannot answer now: its key ") and rows[0]["role"] == "primary"
    agent = pa._agent_overview({"runtime": {"models": rows, "apps": []}})
    assert agent["runtime"]["models"] == [{"state": want[0]}]

    # the device check's llm row, as the launcher runs it (the store's key, or its problem, handed over)
    lines = boot.app_model_lines(egress=eg, keychain_problem=problem_words, key_offered=True)
    if usable:
        assert lines[0].endswith(", selected in Settings › Models.")
    elif problem == "needs_consent":                                  # not selected: never called selected (N2)
        assert "is allowed in Settings › Models, but it is not selected and cannot answer now." in lines[0] and "is selected" not in lines[0]
    else:
        assert lines[0].endswith(f"selected in Settings › Models, but it cannot answer now: {eg.cannot_answer(a, problem)}.")
    if problem_words:
        assert problem_words in lines[1]                             # the precise reason the launcher read stays in the key line (WX-1)
    if state == "missing_item":
        assert "is missing" in lines[1] and "cannot be read" not in lines[1], lines[1]

    # InstallationConfig.choice: no fallback while a choice exists; its words from the same key state
    m, words = cfg.choice("sidekick")
    assert (m is None) is (side is not None) and words == side
    if problem == "key_inaccessible":                                 # N5: the status's remedy (a different key: restore it, not Start again)
        assert st["remedy"] in words
        if state == "inaccessible_key_mismatch":
            assert dc.KEY_MISMATCH in words and "Start & open" not in words and "launcher window" not in words, words

    # the suite's words (the Store build's guidance, and the written file's words)
    suite = cfg.suite_env_guidance()
    if problem in ("key_inaccessible", "key_missing", "needs_consent") and state != "missing_env":
        assert suite["model"] is False and "No model is allowed" not in suite["words"] and status["models"]["problems"]["apps"] in suite["words"]
    else:
        assert suite["model"] is True
    if state == "inaccessible_key_mismatch":                            # N5: the suite card gives the mismatch remedy
        assert dc.KEY_MISMATCH in suite["words"] and "Start & open" not in suite["words"], suite["words"]
    if state == "missing_env":                                          # the address still goes to the suite, but its words say the key is missing
        assert "is not set for this app" in suite["words"] and "cannot use it" in suite["words"], suite["words"]
    elif suite["model"] is True:
        assert "key is missing" not in suite["words"], suite["words"]

    # Sidekick: the words of a failed attempt (a kept key that cannot be read) and of a model that needs confirming
    said = []
    if problem in ("key_inaccessible", "key_missing"):
        reply = pa._model_failure_reply(SimpleNamespace(reason="key_unavailable", detail={}), desktop=True, context=SimpleNamespace(egress=eg))
        said.append(reply["text"])
        assert reply["model_error"]["reason"] == "key_unavailable"
        if problem == "key_inaccessible":
            assert reply["text"].startswith("The key kept for the model cannot be read now: the app's credential store is not open. ")
            assert st["remedy"] in reply["text"]
        else:                                                         # N3: missing says missing, never "cannot be read"
            assert reply["text"].startswith("The key kept for the model is missing") and st["remedy"] in reply["text"]
    if state in ("none_needed", "missing_env"):
        # N4: a 401 to a request sent without any key: the server asks for one, the reply never says a key was refused
        reply = pa._model_failure_reply(SimpleNamespace(reason="credentials", detail={"http_status": 401}), desktop=True,
                                        context=SimpleNamespace(egress=eg))
        said.append(reply["text"])
        assert reply["text"].startswith("The model server asks for a key (HTTP 401).") and "refused the key" not in reply["text"], reply["text"]
        if state == "missing_env":
            assert f"the variable {ENV_NAME} is not set for this app" in reply["text"]
    if state == "readable":                                           # a key that was sent and refused is still said as refused
        reply = pa._model_failure_reply(SimpleNamespace(reason="credentials", detail={"http_status": 401}), desktop=True,
                                        context=SimpleNamespace(egress=eg))
        assert reply["text"].startswith("The model provider refused the key (HTTP 401).")

    # N3: the web Test and the launcher Test (and Save's test) say the key's own state
    tested = [eg.test(a.id)["words"], cli.handle({"op": "test", "id": a.id}, egress=eg, credentials=eg.credentials)["test"]["words"]]
    if problem in ("key_inaccessible", "key_missing") and state != "missing_env":
        tested.append(eg.check_before_save(a.url, model=a.model, allow_external=True)["words"])
    said.extend(tested)
    if problem == "key_missing" and state == "missing_item":
        assert all(t.startswith("The key kept for this address is missing. Enter the key again in Settings › Models.")
                   or t.startswith("The model was not asked: The key kept for this address is missing.") for t in tested), tested
    if problem == "key_inaccessible":
        assert all("The key kept for this address cannot be read now: " in t for t in tested), tested
    if problem == "needs_consent":
        reply = pa._with_model_setup({"text": ""}, desktop=True, status=st)
        said.append(reply["text"])
        assert "No model is set up" not in reply["text"] and "needs your confirmation again" in reply["text"]

    _truthful(state, st, view, status, rows, lines, words or "", suite["words"], *said)


@pytest.mark.parametrize("state", ["inaccessible_locked", "missing_item", "readable", "none_needed_store_closed", "needs_consent"])
def test_the_browser_routes_and_sidekick_say_the_same(state, quiet, srv, monkeypatch):
    """GET /api/model-egress, the Summary overview and a Sidekick question, through the real routes of the desktop sidecar."""
    from tests._desktop_world import PROJECT, DesktopWorld
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    seed, _ = make_state(state, quiet / "seed", srv.url)
    w = DesktopWorld(quiet / "w", monkeypatch, apps=True)
    # the person's saved endpoint and credential store, in the places the sidecar reads
    import shutil
    shutil.copytree(quiet / "seed" / "context", w.context_dir, dirs_exist_ok=True)
    monkeypatch.setattr(dc, "CREDENTIALS", seed.credentials)
    if state == "needs_consent":
        from agentic_os.app import llm
        monkeypatch.setattr(llm, "_is_in_boundary_host", lambda *a, **k: False)
    key, usable, problem, answering = EXPECT[state]
    view = w.get("/api/model-egress").json()
    ep = view["endpoints"][0]
    assert (ep["key"], ep["usable"], ep["problem"]) == (key, usable, problem) and ep["in_use"] is bool(answering)
    assert view["answering"] == (ep["id"] if answering else None) and view["selected_problem"] == problem
    assert view["serving"] == view["selected"] == (None if state == "needs_consent" else ep["id"])
    ov = w.get(f"/api/projects/{PROJECT}/overview").json()
    assert ov["runtime"]["models"][0]["state"] == ("ok" if usable else "mut" if state == "needs_consent" else "warn")
    before = len(srv.auth)
    reply = w.post("/api/sidekick", {"ctx": {"section": "Applications"}, "text": "Please write a haiku about moss on old stones"}).json()
    if usable:
        assert len(srv.auth) > before
    else:
        assert len(srv.auth) == before                                # nothing is sent without its key, or before consent
    if state == "inaccessible_locked":
        assert "the app's credential store is not open" in reply["text"] and "Enter the key again" not in reply["text"]
    if state == "missing_item":
        assert "is missing" in reply["text"] and "Enter the key again" in reply["text"]
    _truthful(state, view, ov["runtime"]["models"], reply["text"])
    assert KEY not in json.dumps(view) + json.dumps(ov) + json.dumps(reply)


# ── S8: a saved key is kept on Confirm again, configuration updates and retries ──────────────────────────────────────────────
@pytest.mark.parametrize("store_open", [False, True])
def test_confirm_again_keeps_the_saved_key_with_the_store_open_or_closed(store_open, quiet, srv):
    ctx, store = quiet / "context", quiet / "credentials"
    a = ModelEgress(ctx, credentials=_open(store)).authorize(srv.url, categories=["question"], model="m", key=KEY)
    eg = ModelEgress(ctx, credentials=_open(store) if store_open else _closed(store))
    files_before = sorted(p.name for p in store.rglob("*") if p.is_file())
    b = eg.authorize(srv.url, categories=["question", "knowledge"], model="m", roles=["sidekick"])   # Confirm again: nothing key-related
    assert b.id == a.id and b.key_stored and eg.list() == [b]
    assert sorted(p.name for p in store.rglob("*") if p.is_file()) == files_before                 # nothing deleted, nothing rewritten
    c = eg.authorize(srv.url, categories=["question"], model="m", keep_key=True)                   # keep_key: accepted, the same
    assert c.id == a.id and c.key_stored
    reopened = ModelEgress(ctx, credentials=_open(store))
    assert reopened.key_for(reopened.list()[0]) == KEY and reopened.key_state(reopened.list()[0]) == "readable"


def test_forget_key_removes_it_and_a_new_key_replaces_it(quiet, srv):
    ctx, store = quiet / "context", quiet / "credentials"
    creds = _open(store)
    eg = ModelEgress(ctx, credentials=creds)
    a = eg.authorize(srv.url, categories=["question"], model="m", key=KEY)
    b = eg.authorize(srv.url, categories=["question"], model="m", key="sk-test-B801-other-key")
    assert b.id != a.id and creds.names() == [credential_name(b.id)] and creds.get(credential_name(b.id)) == "sk-test-B801-other-key"
    c = eg.authorize(srv.url, categories=["question"], model="m", forget_key=True)
    assert not c.key_stored and creds.names() == [] and eg.key_state(c) == "none_needed"


def test_after_the_key_is_removed_and_saved_anyway_sidekick_says_the_server_asks_for_a_key(quiet, srv, monkeypatch):
    """N4: the remove box plus Save anyway past the failed test (401) keeps an endpoint with no key. Sidekick's question is then sent without a
    key and the server answers 401: the reply says the server asks for a key and none is saved, as Test does, never that a key was refused."""
    from tests._desktop_world import DesktopWorld
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    w = DesktopWorld(quiet / "w", monkeypatch, apps=True)
    monkeypatch.setattr(dc, "CREDENTIALS", _open(quiet / "credentials"))
    body = {"url": srv.url, "model": "m", "categories": ["question"]}
    assert w.post("/api/model-egress", {**body, "key": KEY}).status_code == 200
    r = w.post("/api/model-egress", {**body, "forget_key": True})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "test_failed"
    r = w.post("/api/model-egress", {**body, "forget_key": True, "save_anyway": True})
    assert r.status_code == 200 and r.json()["authorization"]["key_stored"] is False
    n = len(srv.auth)
    reply = w.post("/api/sidekick", {"ctx": {"section": "Applications"}, "text": "Please write a haiku about moss on old stones"}).json()
    assert len(srv.auth) > n and set(srv.auth[n:]) == {""}                  # asked, and without a key
    assert reply["text"].startswith("The model server asks for a key (HTTP 401). None is saved for it, so none was sent"), reply["text"]
    assert "refused the key" not in reply["text"] and reply["model_error"]["reason"] == "credentials"
    test = w.post(f"/api/model-egress/{r.json()['authorization']['id']}/test", {}).json()
    assert "asks for a key (HTTP 401)" in json.dumps(test)


def test_a_retry_after_a_failed_write_keeps_the_saved_key(quiet, srv, monkeypatch):
    ctx, store = quiet / "context", quiet / "credentials"
    creds = _open(store)
    a = ModelEgress(ctx, credentials=creds).authorize(srv.url, categories=["question"], model="m", key=KEY)
    eg = ModelEgress(ctx, credentials=_closed(store))
    real = eg._write
    monkeypatch.setattr(eg, "_write", lambda rows: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    with pytest.raises(ContextError) as e:
        eg.authorize(srv.url, categories=["question", "knowledge"], model="m")
    assert e.value.code == "settings_not_saved"
    assert creds.get(credential_name(a.id)) == KEY and eg.list()[0].id == a.id                     # the failure dropped nothing
    monkeypatch.setattr(eg, "_write", real)
    b = eg.authorize(srv.url, categories=["question", "knowledge"], model="m")                    # the retry
    assert b.id == a.id and b.key_stored and creds.get(credential_name(a.id)) == KEY


def test_the_browser_route_and_the_launcher_command_keep_the_key_on_confirm_again_while_the_store_is_closed(quiet, srv, monkeypatch):
    from tests._desktop_world import DesktopWorld
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    store = quiet / "credentials"
    w = DesktopWorld(quiet / "w", monkeypatch, apps=True)
    monkeypatch.setattr(dc, "CREDENTIALS", _open(store))
    a = w.post("/api/model-egress", {"url": srv.url, "model": "m", "categories": ["question"], "key": KEY}).json()["authorization"]
    closed = _closed(store)
    monkeypatch.setattr(dc, "CREDENTIALS", closed)
    body = {"url": srv.url, "model": "m", "categories": ["question", "knowledge"]}
    r = w.post("/api/model-egress", body)                     # the test before saving cannot use the kept key: said, and nothing is asked
    assert r.status_code == 422 and r.json()["detail"]["error"] == "test_failed"
    assert "cannot be read now" in r.json()["detail"]["detail"] and "Enter the key again" not in r.json()["detail"]["detail"]
    r = w.post("/api/model-egress", {**body, "save_anyway": True})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["authorization"]["id"] == a["id"] and got["authorization"]["key_stored"] is True
    assert got["endpoints"][0]["key"] == "inaccessible" and got["selected_problem"] == "key_inaccessible" and got["answering"] is None
    # the launcher's Model view saves through the same path (its empty key field sends keep_key: true)
    eg = ModelEgress(w.context_dir, credentials=closed)
    out = cli.handle({"op": "authorize", "url": srv.url, "model": "m", "categories": ["question"], "keep_key": True, "save_anyway": True},
                     egress=eg, credentials=closed)
    assert out["ok"] is True and out["authorization"]["id"] == a["id"] and out["authorization"]["key_stored"] is True
    out = cli.handle({"op": "authorize", "url": srv.url, "model": "m", "categories": ["question"], "save_anyway": True}, egress=eg, credentials=closed)
    assert out["authorization"]["id"] == a["id"] and out["authorization"]["key_stored"] is True
    assert KEY not in r.text and KEY not in json.dumps(out)


# ── recovery: after the store opens, the same endpoint answers with the same key ────────────────────────────────────────
def test_after_the_store_opens_the_same_endpoint_answers_without_the_key_entered_again(quiet, srv):
    ctx, store = quiet / "context", quiet / "credentials"
    a = ModelEgress(ctx, credentials=_open(store)).authorize(srv.url, categories=["question"], model="m", key=KEY)
    creds = _closed(store)                                    # this run's launcher could not read the store's key (locked, Cancel, Deny)
    eg = ModelEgress(ctx, credentials=creds)
    eg.authorize(srv.url, categories=["question"], model="m")                 # Confirm again meanwhile: the key stays
    st = eg.model_status()
    assert st["selected"] == a.id and st["answering"] is None and st["problem"] == "key_inaccessible"
    assert eg.chat_model(eg.decide({"question"}, role="sidekick"), parts={}).complete("s", "u") == "" and srv.auth == []
    assert dc.feed(_record(STORE_KEY), credentials=creds) is True             # the next Start & open hands the key over (no restart)
    st = eg.model_status()
    assert st["selected"] == st["answering"] == a.id and st["problem"] is None and st["endpoints"][a.id]["key"] == "readable"
    assert eg.chat_model(eg.decide({"question"}, role="sidekick"), parts={}).complete("s", "u") == "ready"
    assert srv.auth == ["Bearer " + KEY] and eg.list()[0].id == a.id and eg.test(a.id)["ok"] is True


def test_after_the_store_opens_the_browser_and_sidekick_recover_in_the_same_process(quiet, srv, monkeypatch):
    from tests._desktop_world import DesktopWorld
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    store = quiet / "credentials"
    w = DesktopWorld(quiet / "w", monkeypatch, apps=True)
    monkeypatch.setattr(dc, "CREDENTIALS", _open(store))
    a = w.post("/api/model-egress", {"url": srv.url, "model": "m", "categories": ["question"], "key": KEY}).json()["authorization"]
    closed = _closed(store)
    monkeypatch.setattr(dc, "CREDENTIALS", closed)
    assert w.get("/api/model-egress").json()["answering"] is None
    ask = {"ctx": {"section": "Applications"}, "text": "Please write a haiku about moss on old stones"}
    n = len(srv.auth)
    w.post("/api/sidekick", ask)
    assert len(srv.auth) == n
    dc.feed(_record(STORE_KEY), credentials=closed)
    view = w.get("/api/model-egress").json()
    assert view["answering"] == view["selected"] == a["id"] and view["endpoints"][0]["in_use"] is True
    w.post("/api/sidekick", ask)
    assert srv.auth[n:] and set(srv.auth[n:]) == {"Bearer " + KEY}


def test_a_closed_store_is_not_probed_for_the_item(quiet, srv, monkeypatch):
    """Inaccessible is decided from the store being closed: the item is not read (a read would fail anyway, and must not turn it into missing)."""
    ctx, store = quiet / "context", quiet / "credentials"
    ModelEgress(ctx, credentials=_open(store)).authorize(srv.url, categories=["question"], model="m", key=KEY)
    creds = _closed(store)
    monkeypatch.setattr(creds, "get", lambda name: pytest.fail("the item was probed while the store is closed"))
    eg = ModelEgress(ctx, credentials=creds)
    assert eg.key_state(eg.list()[0]) == "inaccessible"
