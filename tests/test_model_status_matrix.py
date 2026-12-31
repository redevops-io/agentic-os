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
from agentic_os.model_egress import HTTPS_REQUIRED, HTTPS_RULE, KEY_STATES, NEEDS_CONSENT, REMOVE_KEY_BOX, ModelEgress, credential_name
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
#: ``https_*``: a key kept (store open or closed) or named by a variable (set, or unset with the store closed) for a plain-http address outside
#: this computer's network, saved by a build before B8-01 F5 (the row a 0.1.12 tester may have, N-A1). Nothing is sent there, so it cannot
#: answer, whatever the key's state: problem ``https_required`` comes before ``key_inaccessible`` and ``key_missing``.
HTTPS_STATES = ["https_kept_open", "https_kept_closed", "https_env_set", "https_env_unset_closed"]
STATES = ["none_needed", "none_needed_store_closed", "readable", "inaccessible_locked", "inaccessible_cancelled", "inaccessible_denied",
          "inaccessible_key_mismatch", "missing_item", "missing_env", "needs_consent", *HTTPS_STATES]
#: state -> (key, usable, problem, answering is the endpoint)
EXPECT = {"none_needed": ("none_needed", True, None, True), "none_needed_store_closed": ("none_needed", True, None, True),
          "readable": ("readable", True, None, True),
          **{f"inaccessible_{w}": ("inaccessible", False, "key_inaccessible", False) for w in ("locked", "cancelled", "denied", "key_mismatch")},
          "missing_item": ("missing", False, "key_missing", False), "missing_env": ("missing", False, "key_missing", False),
          "needs_consent": ("none_needed", False, "needs_consent", False),
          "https_kept_open": ("readable", False, "https_required", False), "https_kept_closed": ("inaccessible", False, "https_required", False),
          "https_env_set": ("readable", False, "https_required", False), "https_env_unset_closed": ("missing", False, "https_required", False)}


def _http_outside(monkeypatch):
    """Make the test server's loopback address count as a plain-http address outside this computer's network (as 0.0.0.0 did after TF-11),
    so that the real rule can be exercised against a server this test runs."""
    from agentic_os import model_egress as me
    monkeypatch.setattr(me, "plain_http_allowed", lambda host: False)


def _https_state(state: str, root: Path, url: str, monkeypatch, environ=None):
    """An outside endpoint at a plain-http address with a kept key or a key variable, saved as a build before F5 saved it (that build allowed
    it: here the address still counts as private while it is saved), then read with today's rule (the address is outside and plain http)."""
    ctx, store = root / "context", root / "credentials"
    env = {ENV_NAME: "set-when-saved"} if "env" in state else {}
    kw = {"key_env": ENV_NAME} if "env" in state else {"key": KEY}
    ModelEgress(ctx, credentials=_open(store), environ=env, in_boundary=lambda u: False).authorize(url, categories=CATS, model="m", roles=ROLES,
                                                                                                   allow_external=True, **kw)
    _http_outside(monkeypatch)
    reader = _closed(store) if state.endswith("closed") else _open(store)
    read_env = {} if state == "https_env_unset_closed" else env if "env" in state else ({} if environ is None else environ)
    return ModelEgress(ctx, credentials=reader, environ=read_env, in_boundary=lambda u: False), (CLOSED["locked"] if state == "https_kept_closed" else "")


def make_state(state: str, root: Path, url: str, environ=None, monkeypatch=None):
    """(egress, keychain_problem) for ``state``: the endpoint saved as the person saves it, then read as the sidecar reads it."""
    ctx, store = root / "context", root / "credentials"
    if state.startswith("https_"):
        return _https_state(state, root, url, monkeypatch, environ)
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
        # (the macOS and Windows remedies may say that the app's item in the computer's secret store is missing: never the key itself)
        assert "key is missing" not in blob and "Key: missing" not in blob and "enter it again" not in blob and "Enter the key again" not in blob, blob
        assert "nothing needs to be entered again" not in blob, blob                     # N-D2: false while the store's item is gone
    if state.startswith("missing"):
        assert "credential store is not open" not in blob and "cannot be read" not in blob and "Start & open" not in blob, blob
    if state.startswith("https_"):
        # N-A1: never "your questions go to" it, and never the store's remedy (opening the store does not make it answer)
        assert "Your questions go to" not in blob and "To read the saved key:" not in blob and "Enter the key again" not in blob, blob


@pytest.mark.parametrize("state", STATES)
def test_every_surface_says_the_same_true_status(state, quiet, srv, monkeypatch):
    eg, problem_words = make_state(state, quiet, srv.url, monkeypatch=monkeypatch)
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
        # N-D2: true also when the store's item is missing or replaced (the sidecar cannot tell): never "nothing needs to be entered again"
        assert e["problem_words"].endswith("It is not removed: once the app's credential store opens again, it is used without being entered again.")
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
    elif problem == "https_required":
        # N-A1: the https rule, then what can be done: the https:// address, or the address without its key (the remove box for a kept key)
        if "kept" in state:
            step = f"tick “{REMOVE_KEY_BOX}” in Settings › Models, then Authorize this address again"
            if state.endswith("closed"):
                step += " (the box is shown while the app's credential store is open)"
            remedy = f"Use the server's https:// address in Settings › Models or, if the server needs no key, remove its saved key: {step}."
        else:
            # a key variable is kept when the address is authorized again (N-L8), so the way without it is Revoke first
            remedy = ("Use the server's https:// address in Settings › Models or, if the server needs no key, revoke this address in Settings › "
                      "Models, then authorize it again with no key.")
        assert st["remedy"] == remedy, st["remedy"]
        assert st["words"] == (f"{srv.url} (m) is selected, but it cannot answer now: a key is sent only over https:// to an address outside "
                               f"this computer and its private network. {remedy}"), st["words"]
        assert e["problem_words"] == ("Nothing is sent to it: a key is sent only over https:// to an address outside this computer and its "
                                      f"private network. {remedy}"), e["problem_words"]
        assert "Start & open" not in st["words"] and "cannot be read" not in st["words"] and "missing" not in st["words"]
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
        assert "cannot be read now (the app's credential store is not open)" in side and "it is used without being entered again" in side
    elif state == "missing_item":
        assert "is missing" in side and "Enter it again in Settings › Models" in side
    elif problem == "needs_consent":
        assert "needs your confirmation again" in side
    elif problem == "https_required":
        assert side == (f"The model you chose for Sidekick is not used: its address is plain http:// outside your network. {HTTPS_RULE} "
                        f"{st['remedy']}"), side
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
    elif problem == "https_required":
        assert rows[0]["detail"] == ("Selected, but it cannot answer now: a key is sent only over https:// to an address outside this computer "
                                     "and its private network.") and rows[0]["role"] == "primary"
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
    if problem in ("key_inaccessible", "key_missing", "needs_consent", "https_required") and state != "missing_env":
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
        elif state == "missing_item":                                 # N3: missing says missing, never "cannot be read"
            assert reply["text"].startswith("The key kept for the model is missing") and st["remedy"] in reply["text"]
        else:                                                         # F1: the variable is named; never a refused key, never "kept"
            assert reply["text"].startswith(f"The model's key is missing: the variable {ENV_NAME} is not set for this app, so nothing was "
                                            "sent to it."), reply["text"]
            assert "refused" not in reply["text"] and "kept" not in reply["text"], reply["text"]
            assert "nter its key in Settings › Models instead, test it there, then ask again." in reply["text"], reply["text"]
    if state in ("none_needed", "missing_env"):
        # N4: a 401 to a request sent without any key: the server asks for one, the reply never says a key was refused
        reply = pa._model_failure_reply(SimpleNamespace(reason="credentials", detail={"http_status": 401}), desktop=True,
                                        context=SimpleNamespace(egress=eg))
        said.append(reply["text"])
        assert reply["text"].startswith("The model server asks for a key (HTTP 401).") and "refused the key" not in reply["text"], reply["text"]
        if state == "missing_env":
            assert f"the variable {ENV_NAME} is not set for this app" in reply["text"]
    if problem == "https_required":                                   # N-A1: Sidekick sends nothing, and says the status's remedy
        from agentic_os.sidekick_assistant import failure_reason
        chat = eg.chat_model(eg.decide({"question"}, role="sidekick"), parts={})
        assert chat.complete("s", "u") == "" and failure_reason(chat.last_call) == "https_required"
        reply = pa._model_failure_reply(SimpleNamespace(reason="https_required", detail={}), desktop=True, context=SimpleNamespace(egress=eg))
        said.append(reply["text"])
        assert reply["text"].startswith("A key is sent only over https:// to an address outside this computer and its private network, so "
                                        f"nothing was sent to the model. {st['remedy']} Then ask again."), reply["text"]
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
    if state == "missing_env":                                        # W-3: the variable is named, and nothing is sent without its key
        assert all(t.startswith(f"No key was sent: the variable {ENV_NAME} is not set for this app.") for t in tested), tested
        assert all("nter its key in the API key field instead" in t and "Enter its key in the API key field, then try again." not in t
                   for t in tested), tested
        assert srv.auth == [], "Test sends nothing while the key is missing"
    if problem == "https_required":                                   # Test (web and launcher) sends nothing either
        assert tested == [HTTPS_REQUIRED, HTTPS_REQUIRED], tested
    if problem == "needs_consent":
        reply = pa._with_model_setup({"text": ""}, desktop=True, status=st)
        said.append(reply["text"])
        assert "No model is set up" not in reply["text"] and "needs your confirmation again" in reply["text"]

    if problem == "https_required":
        assert srv.auth == [], "nothing is sent to a plain-http outside address with a key, by Sidekick or Test"
    _truthful(state, st, view, status, rows, lines, words or "", suite["words"], *said)


@pytest.mark.parametrize("state", ["inaccessible_locked", "missing_item", "readable", "none_needed_store_closed", "needs_consent",
                                   "https_kept_open", "https_kept_closed"])
def test_the_browser_routes_and_sidekick_say_the_same(state, quiet, srv, monkeypatch):
    """GET /api/model-egress, the Summary overview and a Sidekick question, through the real routes of the desktop sidecar."""
    from tests._desktop_world import PROJECT, DesktopWorld
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    seed, _ = make_state(state, quiet / "seed", srv.url, monkeypatch=monkeypatch)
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


# ── B8-01 final round: F1, F5, W-2/N5-L, W-3, W-C2, W-C3, F7, F8 ────────────────────────────────────────────────────────────────
def _env_row(root: Path, url: str, environ=None) -> ModelEgress:
    """An endpoint that reads its key from ENV_NAME (an installation upgraded from 0.1.11), saved while the variable was set, read without it."""
    ctx, store = root / "context", root / "credentials"
    ModelEgress(ctx, credentials=_open(store), environ={ENV_NAME: "set-when-saved"}).authorize(url, categories=CATS, model="m", roles=ROLES,
                                                                                               key_env=ENV_NAME)
    return ModelEgress(ctx, credentials=_open(store), environ={} if environ is None else environ)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_f1_a_key_variable_that_is_not_set_sends_nothing_and_sidekick_says_the_key_is_missing(value, quiet, srv):
    """F1: a row that names a key variable which is unset (or empty) has a MISSING key: nothing is sent to its server (as for a kept key
    that cannot be read), and Sidekick says the key is missing and how to give it, never that the provider refused a key."""
    eg = _env_row(quiet, srv.url, environ={} if value is None else {ENV_NAME: value})
    a = eg.list()[0]
    assert eg.key_state(a) == "missing" and eg.model_status()["problem"] == "key_missing"
    chat = eg.chat_model(eg.decide({"question"}, role="sidekick"), parts={"questions": 1})
    assert chat.complete("s", "u") == "" and chat.last_call["reason"] == "key_unavailable" and chat.context_window() == 0
    assert srv.auth == [], "nothing is sent while the key is missing"
    from agentic_os.sidekick_assistant import failure_reason
    reason = failure_reason(chat.last_call)
    reply = pa._model_failure_reply(SimpleNamespace(reason=reason, detail={}), desktop=True, context=SimpleNamespace(egress=eg))
    assert reply["text"].startswith(f"The model's key is missing: the variable {ENV_NAME} is not set for this app, so nothing was sent to it.")
    assert "refused" not in reply["text"] and "cannot be read" not in reply["text"], reply["text"]


def test_f1_a_keyless_row_still_sends_with_no_key(quiet, srv):
    """No key variable and no saved key: the question still goes to the server, with no key (a local or keyless server), as before."""
    ctx, store = quiet / "context", quiet / "credentials"
    ModelEgress(ctx, credentials=_open(store)).authorize(srv.url, categories=CATS, model="m", roles=ROLES)
    eg = ModelEgress(ctx, credentials=_open(store), environ={})
    eg.chat_model(eg.decide({"question"}, role="sidekick"), parts={}).complete("s", "u")
    assert srv.auth and set(srv.auth) == {""}


def test_f1_sidekick_through_the_desktop_routes_sends_nothing_for_an_unset_key_variable(quiet, srv, monkeypatch):
    from tests._desktop_world import DesktopWorld
    import shutil
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    seed = _env_row(quiet / "seed", srv.url)
    w = DesktopWorld(quiet / "w", monkeypatch, apps=True)
    shutil.copytree(quiet / "seed" / "context", w.context_dir, dirs_exist_ok=True)
    monkeypatch.setattr(dc, "CREDENTIALS", seed.credentials)
    reply = w.post("/api/sidekick", {"ctx": {"section": "Applications"}, "text": "Please write a haiku about moss on old stones"}).json()
    assert srv.auth == [], "the question was not sent without its key"
    assert f"the variable {ENV_NAME} is not set for this app" in reply["text"] and "refused the key" not in reply["text"], reply["text"]
    assert reply["model_error"]["reason"] == "key_unavailable"


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
@pytest.mark.parametrize("store_open", [True, False])
def test_w3_test_of_an_unset_key_variable_names_it_and_offers_the_key_field(platform, store_open, quiet, srv, monkeypatch):
    """W-3 / N-L6: Test of a row whose key comes from a variable that is not set says that variable is not set for this app (by name) and,
    where this app can keep a key, offers the API key field instead; it never says only "enter its key in the API key field"."""
    monkeypatch.setattr("sys.platform", platform)
    eg = _env_row(quiet, srv.url)
    if not store_open:
        eg = ModelEgress(quiet / "context", credentials=_closed(quiet / "credentials"), environ={})
    a = eg.list()[0]
    words = eg.test(a.id)["words"]
    assert words.startswith(f"No key was sent: the variable {ENV_NAME} is not set for this app. ") and srv.auth == []
    assert "Enter its key in the API key field, then try again." not in words
    if store_open:
        lead = " Enter its key" if platform == "darwin" else " Or enter its key"           # a Mac app gets no shell variable at all
        assert lead + " in the API key field instead, then save this address again." in words, words
    else:
        assert "API key field" not in words, words                                         # a closed store cannot keep a key either
    if platform == "darwin":
        assert "does not receive variables set in a shell" in words
    else:
        assert "AGENTIC_OS_SIDECAR_ENV" in words
    # the same words follow "The server asks for a key" wherever a key variable is named (list models, the check before saving)
    assert eg.key_help(ENV_NAME).startswith(f"No key was sent: the variable {ENV_NAME} is not set for this app.")


@pytest.mark.parametrize("store_open", [False, True])
def test_f5_a_kept_key_is_never_kept_for_a_plain_http_outside_address_whatever_the_store_state(store_open, quiet, srv, monkeypatch):
    """F5: Confirm again / Save anyway / re-authorize of a needs-consent plain-http row, confirmed as outside, used to keep the key while the
    store was closed (and the key was then sent over plain http after unlock). The https rule now applies to a kept key as to a typed one,
    open store or closed: the same refusal, nothing changed or deleted. The explicit removal still works (no new approval)."""
    ctx, store = quiet / "context", quiet / "credentials"
    a = ModelEgress(ctx, credentials=_open(store), in_boundary=lambda u: True).authorize(srv.url, categories=["question"], model="m", key=KEY)
    _http_outside(monkeypatch)
    creds = _open(store) if store_open else _closed(store)
    eg = ModelEgress(ctx, credentials=creds, in_boundary=lambda u: False)
    assert eg.list()[0].needs_consent
    files_before = sorted((p.name, p.read_bytes()) for p in store.rglob("*") if p.is_file())
    # N-A2: the refusal names the way to keep the address without its key (the remove box; shown while the store is open)
    step = f"tick “{REMOVE_KEY_BOX}” in Settings › Models, then Authorize this address again"
    refused = (f"{HTTPS_REQUIRED} To keep this address without its key, {step}"
               + ("" if store_open else " (the box is shown while the app's credential store is open)") + ".")
    for kw in ({}, {"keep_key": True}):
        with pytest.raises(ContextError) as e:
            eg.authorize(srv.url, categories=["question"], model="m", allow_external=True, **kw)
        assert e.value.code == "https_required" and e.value.message == refused, e.value.message
    with pytest.raises(ContextError) as e:                          # the check before saving refuses the same way, before asking anything
        eg.check_before_save(srv.url, model="m", allow_external=True)
    assert e.value.code == "https_required" and e.value.message == refused
    assert eg.list()[0].id == a.id and eg.list()[0].key_stored and eg.list()[0].needs_consent      # nothing changed
    assert sorted((p.name, p.read_bytes()) for p in store.rglob("*") if p.is_file()) == files_before
    assert srv.auth == []
    b = eg.authorize(srv.url, categories=["question"], model="m", allow_external=True, forget_key=True)   # the explicit removal: allowed
    assert not b.key_stored and b.boundary == "outside"
    assert HTTPS_REQUIRED.startswith("A key is sent only over https:// to an address outside this computer and its private network.")


def test_f5_a_key_is_never_sent_over_plain_http_to_an_outside_endpoint(quiet, srv, monkeypatch):
    """F5, the send-time guard: an outside endpoint with a key reached over plain http (however it came to be saved) is sent nothing, by
    Sidekick, the planner, Test, listing its models or the suite, and the words are the https rule's."""
    ctx, store = quiet / "context", quiet / "credentials"
    ModelEgress(ctx, credentials=_open(store), in_boundary=lambda u: False).authorize(srv.url, categories=CATS, model="m", roles=ROLES,
                                                                                      allow_external=True, key=KEY)
    _http_outside(monkeypatch)
    eg = ModelEgress(ctx, credentials=_open(store), in_boundary=lambda u: False)
    a = eg.list()[0]
    from agentic_os.sidekick_assistant import failure_reason
    assert a.boundary == "outside" and a.key_stored and eg.key_blocked(a)
    chat = eg.chat_model(eg.decide({"question"}, role="sidekick"), parts={})
    assert chat.complete("s", "u") == "" and failure_reason(chat.last_call) == "https_required"
    reply = pa._model_failure_reply(SimpleNamespace(reason="https_required", detail={}), desktop=True, context=SimpleNamespace(egress=eg))
    assert reply["text"].startswith("A key is sent only over https:// to an address outside this computer and its private network, so nothing "
                                    "was sent to the model."), reply["text"]
    assert eg.test(a.id)["words"] == HTTPS_REQUIRED and eg.list_models(auth_id=a.id)["words"] == HTTPS_REQUIRED
    cfg = ic.InstallationConfig(egress=eg, state_dir=str(quiet / "state"))
    assert cfg.model_for("apps", named_only=True) is None and cfg.suite_environment() == {}
    m, words = cfg.choice("sidekick")
    assert m is None and HTTPS_RULE in words and eg.model_status()["remedy"] in words, words
    assert srv.auth == [], "no request, with or without the key"


def test_f5_an_https_or_private_address_keeps_its_key_as_before(quiet, srv):
    """The rule is the existing one only: a private plain-http address (the test server's loopback) keeps its key on Confirm again."""
    ctx, store = quiet / "context", quiet / "credentials"
    a = ModelEgress(ctx, credentials=_open(store), in_boundary=lambda u: False).authorize(srv.url, categories=["question"], model="m",
                                                                                          allow_external=True, key=KEY)
    eg = ModelEgress(ctx, credentials=_closed(store), in_boundary=lambda u: False)
    b = eg.authorize(srv.url, categories=["question"], model="m", allow_external=True)
    assert b.id == a.id and b.key_stored and not eg.key_blocked(b)


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_w2_n5l_wc2_f7_the_closed_store_words_fit_the_platform_and_its_causes(platform, quiet, srv, monkeypatch):
    """W-2: on Windows a closed store is the app's entry in Credential Manager missing, damaged or unreadable: the remedy says so and how to
    restore it, not only "quit and reopen". N5-L: on Linux, no keyring service or an unreadable key file is not fixed by unlocking: said.
    W-C2: never "keychain" on Windows or Linux. F7: the macOS remedy fits both prompts (Always Allow, or OK on the locked-keychain prompt)."""
    monkeypatch.setattr("sys.platform", platform)
    remedy = dc.unavailable_remedy(platform)
    words = " ".join([remedy, dc.unavailable_words(platform), dc.key_mismatch_words(platform), dc.store_name(platform)])
    if platform == "win32":
        assert "Windows Credential Manager is missing, damaged or could not be read" in remedy and "restore it" in remedy
        assert "quitting the app does not bring it back" in remedy and "Model view" in remedy
        assert "keychain" not in words.lower() and "Windows Credential Manager" in dc.unavailable_words(platform)
    elif platform == "linux":
        assert "cancelled or timed out" in remedy and "If no keyring service is running, the app's keyring item is missing or replaced, or the app's key file cannot be read" in remedy
        assert "unlocking does not help" in remedy and "Model view" in remedy
        assert "keychain" not in words.lower() and "keyring" in dc.unavailable_words(platform)
    else:
        assert "Always Allow" in remedy and "or OK, when that prompt offers only Cancel and OK" in remedy
        # N-D2: a missing or replaced keychain item is not fixed by unlocking, and the launcher's Model view says which
        assert "the app's keychain item may be missing or replaced, which unlocking does not fix" in remedy and "Model view" in remedy
        assert "keychain" in dc.unavailable_words(platform)
    # the status every screen shows carries this platform's remedy, worded for reading the saved key
    ctx, store = quiet / "context", quiet / "credentials"
    ModelEgress(ctx, credentials=_open(store)).authorize(srv.url, categories=["question"], model="m", key=KEY)
    st = ModelEgress(ctx, credentials=_closed(store)).model_status()
    from agentic_os.model_egress import reading_remedy
    assert st["problem"] == "key_inaccessible" and st["remedy"] == reading_remedy(remedy) and st["words"].endswith(st["remedy"])


def test_wc3_the_launcher_problem_is_shown_whole_in_the_device_check(quiet, srv):
    """W-C3: the launcher's words for saved keys no key opens (they name a Windows folder twice) were cut off mid-word at 600 characters."""
    folder = "C:\\Users\\tester\\AppData\\Local\\io.redevops.agentic-apps\\credentials"
    problem = (f"Saved keys exist in {folder}, but the key that opens them is missing from Windows Credential Manager, so no new key was made "
               "(it could not open them). Nothing was changed. If the app's entry in Windows Credential Manager can be restored (from a backup, "
               "or the computer and user they were saved on), restore it, then press Start & open in the app's window again. To start again "
               "without them instead: quit "
               f"the app, move the folder {folder} away, then start the app again. The model keys and app connection keys saved in it are then "
               "lost to the app and must be entered again; the folder you moved stays as it was, so it can be put back if the key is found.")
    assert len(problem) > 600
    creds = dc.DesktopCredentials(str(quiet / "credentials"))
    got = boot.open_launcher_key(json.dumps({"keychain_problem": problem}).encode(), credentials=creds)
    assert got == problem
    ctx = quiet / "context"
    # saved in the same folder: its key file is there (a key whose file is gone is missing, B8-01 N-FD1)
    ModelEgress(ctx, credentials=_open(quiet / "credentials")).authorize(srv.url, categories=["question"], model="m", key=KEY)
    lines = boot.app_model_lines(egress=ModelEgress(ctx, credentials=creds), keychain_problem=got, key_offered=True)
    assert problem in lines[1], lines[1]


def test_f2_the_device_check_never_calls_a_row_that_needs_confirming_selected(quiet, srv):
    """F2 (fixed by #1340; held here): the llm row of a needs-consent endpoint says it is allowed but not selected."""
    eg, _ = make_state("needs_consent", quiet, srv.url)
    lines = boot.app_model_lines(egress=eg, key_offered=True)
    assert "is allowed in Settings › Models, but it is not selected and cannot answer now." in lines[0]
    assert "is selected" not in lines[0] and "selected in Settings" not in lines[0].replace("not selected", "")


def test_f8_the_window_reads_carry_the_key_only_where_a_key_may_travel():
    """F8: llama.cpp's /props and Ollama's /api/version and /api/show (asked only of a server on this computer or its network) go with the
    key the chat uses, under the same https rule; with no key, nothing is added."""
    from agentic_os.sidekick_assistant import OpenAICompatModel
    assert OpenAICompatModel("http://127.0.0.1:8080", "m", api_key="k")._key_travels() is True
    assert OpenAICompatModel("http://192.168.1.5:8080", "m", api_key="k")._key_travels() is True
    assert OpenAICompatModel("https://models.example.invalid", "m", api_key="k")._key_travels() is True
    assert OpenAICompatModel("http://0.0.0.0:8080", "m", api_key="k")._key_travels() is False
    assert OpenAICompatModel("http://gpu.lan:8080", "m", api_key="k")._key_travels() is False
    assert OpenAICompatModel("http://127.0.0.1:8080", "m", api_key="")._key_travels() is False


def test_f8_a_keyed_llamacpp_server_tells_its_window_on_the_first_question(quiet):
    """A llama.cpp server started with --api-key answers /props only with the key: the window is read with it (401 before)."""
    from agentic_os import sidekick_assistant as sa
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization", "")))
            ok = self.headers.get("Authorization") == "Bearer " + KEY
            if self.path == "/props" and ok:
                raw = json.dumps({"default_generation_settings": {"n_ctx": 12288}}).encode()
                self.send_response(200)
            elif self.path == "/v1/models" and ok:
                raw = json.dumps({"object": "list", "data": [{"id": "m"}]}).encode()
                self.send_response(200)
            else:
                raw = b"{}"
                self.send_response(401 if not ok else 404)
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{s.server_address[1]}"
        sa._WINDOWS.pop((url, "m"), None)
        assert sa.OpenAICompatModel(url, "m", api_key=KEY).context_window() == 12288
        assert ("/props", "Bearer " + KEY) in seen
    finally:
        s.shutdown()
        s.server_close()


# ── B8-01 https follow-up: N-A1 (the status follows key_blocked), N-A2, N-A3, N-A4, N-C1 ─────────────────────────────────────────────
@pytest.mark.parametrize("state", ["https_kept_open", "https_kept_closed", "https_env_set"])
def test_n_a1_the_api_fields_of_a_selected_row_whose_key_may_not_travel(state, quiet, srv, monkeypatch):
    """N-A1: GET /api/model-egress (the fields the Projects UI reads) for a selected row saved before F5 (plain http, outside, a kept key or
    a key variable): usable false with the server's words, not answering (Set up step 1 not done), never in use, and Test and Sidekick send
    nothing. The UI shows any other problem with usable false as "Selected · cannot answer now" with these words (modelStatus.ts)."""
    from tests._desktop_world import DesktopWorld
    import shutil
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    seed, _ = make_state(state, quiet / "seed", srv.url, monkeypatch=monkeypatch)
    w = DesktopWorld(quiet / "w", monkeypatch, apps=True)
    shutil.copytree(quiet / "seed" / "context", w.context_dir, dirs_exist_ok=True)
    monkeypatch.setattr(dc, "CREDENTIALS", seed.credentials)
    if "env" in state:
        monkeypatch.setenv(ENV_NAME, "set-when-saved")
    view = w.get("/api/model-egress").json()
    ep = view["endpoints"][0]
    assert view["selected"] == view["serving"] == ep["id"] and view["answering"] is None
    assert view["selected_problem"] == "https_required" and view["selected_remedy"] and view["selected_words"].endswith(view["selected_remedy"])
    assert view["selected_words"].startswith(f"{srv.url} (m) is selected, but it cannot answer now: a key is sent only over https://")
    assert ep["selected"] is True and ep["usable"] is False and ep["problem"] == "https_required" and ep["problem_words"]
    assert ep["in_use"] is False and ep["serves_questions"] is False
    assert ep["key"] == {"https_kept_open": "readable", "https_kept_closed": "inaccessible", "https_env_set": "readable"}[state]
    # what the UI composes from them (modelStatus.ts selectedWords: the words, plus the remedy only when the words lack it): said once
    ui = view["selected_words"] + ("" if view["selected_remedy"] in view["selected_words"] else " " + view["selected_remedy"])
    assert ui.count("https:// address") == 1
    ov = w.get(f"/api/projects/{PROJECT_ID()}/overview").json()
    assert ov["runtime"]["models"][0]["state"] == "warn"
    test = w.post(f"/api/model-egress/{ep['id']}/test", {}).json()
    assert HTTPS_REQUIRED in json.dumps(test)
    reply = w.post("/api/sidekick", {"ctx": {"section": "Applications"}, "text": "Please write a haiku about moss on old stones"}).json()
    assert reply["model_error"]["reason"] == "https_required" and view["selected_remedy"] in reply["text"], reply["text"]
    assert srv.auth == [], "Test and Sidekick sent nothing"
    assert KEY not in json.dumps(view) + json.dumps(reply)


def PROJECT_ID() -> str:
    from tests._desktop_world import PROJECT
    return PROJECT


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
@pytest.mark.parametrize("store_open", [True, False])
def test_n_a4_a_key_variable_is_refused_for_a_plain_http_outside_address(platform, store_open, quiet, srv, monkeypatch):
    """N-A4: the https rule applied only to a typed or a kept key, so a fresh install (Linux, Windows: a variable reaches the app) could save a
    key variable for a plain-http outside address, which then sent nothing while it was shown as usable. It is refused with the same words,
    by Authorize and by the check before saving, before anything is asked or written."""
    monkeypatch.setattr("sys.platform", platform)
    _http_outside(monkeypatch)
    ctx, store = quiet / "context", quiet / "credentials"
    eg = ModelEgress(ctx, credentials=_open(store) if store_open else _closed(store), environ={ENV_NAME: "set-for-this-run"},
                     in_boundary=lambda u: False)
    with pytest.raises(ContextError) as e:
        eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True, key_env=ENV_NAME)
    assert e.value.code == "https_required" and e.value.message == HTTPS_REQUIRED
    with pytest.raises(ContextError) as e:
        eg.check_before_save(srv.url, model="m", key_env=ENV_NAME, allow_external=True)
    assert e.value.code == "https_required" and e.value.message == HTTPS_REQUIRED
    assert eg.list() == [] and srv.auth == []
    # the same address without a key is still allowed (a keyless server), and so is a key variable for a private address
    a = eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True)
    assert not a.key_env and not a.key_stored and not eg.key_blocked(a)


def test_n_a2_the_remove_box_keeps_the_address_without_its_key_after_the_refusal(quiet, srv, monkeypatch):
    """N-A2: the refusal of a kept key for a plain-http outside address says that the remove box keeps the address without its key; doing so
    works (no new approval) and the address is then usable, with nothing deleted by the refusal before it."""
    ctx, store = quiet / "context", quiet / "credentials"
    creds = _open(store)
    a = ModelEgress(ctx, credentials=creds, in_boundary=lambda u: False).authorize(srv.url, categories=CATS, model="m", roles=ROLES,
                                                                                   allow_external=True, key=KEY)
    _http_outside(monkeypatch)
    eg = ModelEgress(ctx, credentials=creds, in_boundary=lambda u: False)
    with pytest.raises(ContextError) as e:
        eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True)
    assert f"To keep this address without its key, tick “{REMOVE_KEY_BOX}” in Settings › Models, then Authorize this address again." in e.value.message
    assert creds.get(credential_name(a.id)) == KEY and eg.list()[0].key_stored                      # the refusal deleted nothing
    b = eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True, forget_key=True)
    assert not b.key_stored and not eg.key_blocked(b)
    st = eg.model_status()
    assert st["answering"] == b.id and st["problem"] is None


@pytest.mark.parametrize("store_open", [True, False])
def test_n_a3_a_server_asking_for_a_key_at_a_plain_http_outside_address_is_given_the_https_words(store_open, quiet, monkeypatch):
    """N-A3: the remedy after "The server asks for a key (HTTP 401)" never says to enter the key in the API key field for an address a key may
    not travel to (it would be refused): it says that the key can be sent only to its https:// address. Test, listing, the check before
    saving and Sidekick say so."""
    s = Srv(need_key=True)
    try:
        ctx, store = quiet / "context", quiet / "credentials"
        ModelEgress(ctx, credentials=_open(store), in_boundary=lambda u: False).authorize(s.url, categories=CATS, model="m", roles=ROLES,
                                                                                          allow_external=True)
        _http_outside(monkeypatch)
        eg = ModelEgress(ctx, credentials=_open(store) if store_open else _closed(store), in_boundary=lambda u: False, environ={})
        a = eg.list()[0]
        assert not eg.key_blocked(a) and eg.model_status()["answering"] == a.id                   # keyless: it may be asked, without a key
        want = ("The server asks for a key (HTTP 401). Its key can be sent only to its https:// address: a key is sent only over https:// to an "
                "address outside this computer and its private network. Use the https:// address of that server, then try again.")
        assert eg.test(a.id)["words"] == want
        assert eg.list_models(auth_id=a.id)["words"] == want
        assert eg.list_models(url=s.url, allow_external=True)["words"] == want
        checked = eg.check_before_save(s.url, model="m", allow_external=True)
        assert want in checked["words"] and "API key field" not in checked["words"], checked["words"]
        reply = pa._model_failure_reply(SimpleNamespace(reason="credentials", detail={"http_status": 401}), desktop=True,
                                        context=SimpleNamespace(egress=eg))
        assert reply["text"].startswith("The model server asks for a key (HTTP 401). None is saved for it, so none was sent. Its key can be sent "
                                        "only to its https:// address: "), reply["text"]
        assert "enter its key in Settings" not in reply["text"] and "API key field" not in reply["text"]
        # an https:// address gets the usual words (the API key field while the store is open) as before
        assert "can be sent only to its https:// address" not in eg.key_help(url="https://models.example.invalid")
        assert s.auth and set(s.auth) == {""}                                                     # asked without a key, never with one
    finally:
        s.close()


def test_n_c1_the_needs_consent_remedy_is_said_once(quiet, srv):
    """N-C1: the status of a model that needs confirming again said its remedy twice once a screen added it ("…until you confirm it in Settings
    › Models. Confirm it again in Settings › Models."). The words now end with the remedy, so the UI (words, plus the remedy when they lack
    it) says it once."""
    eg, _ = make_state("needs_consent", quiet, srv.url)
    st = eg.model_status()
    assert st["problem"] == "needs_consent" and st["remedy"] == "Confirm it again in Settings › Models."
    assert st["words"] == ("The model you chose for Sidekick needs your confirmation again: its address no longer counts as inside your network, "
                           "and nothing is sent to it, or to any other model, until then. Confirm it again in Settings › Models.")
    ui = st["words"] + ("" if st["remedy"] in st["words"] else " " + st["remedy"])
    assert ui.count("in Settings › Models") == 1 and ui.count("onfirm it") == 1


# ── B8-01 last round: N-L8, W-N1/N-L11, W-C7 ───────────────────────────────────────────────────────────────────────────────────────
def _consent_env_row(root: Path, url: str, *, store_open: bool = True, environ=None) -> ModelEgress:
    """A 0.1.11 row (Linux keeps a key as a variable): saved as inside with a key variable, read after the stricter rule made it outside, so it
    needs confirming again (the upgrade path of N-L8)."""
    ctx, store = root / "context", root / "credentials"
    ModelEgress(ctx, credentials=_open(store), environ={ENV_NAME: KEY}, in_boundary=lambda u: True).authorize(
        url, categories=CATS, model="m", roles=ROLES, key_env=ENV_NAME)
    reader = _open(store) if store_open else _closed(store)
    return ModelEgress(ctx, credentials=reader, environ={ENV_NAME: KEY} if environ is None else environ, in_boundary=lambda u: False)


@pytest.mark.parametrize("store_open", [True, False])
def test_n_l8_confirm_again_keeps_the_key_variable_of_a_row_that_needs_consent(store_open, quiet, srv):
    """N-L8: Confirm again (the same address and model authorized again with nothing about the key, as Settings sends it with the store open,
    and as the launcher's Model view always sends it) saved the new row without its key variable: the binding was lost and the row read
    "Selected" with no key. The variable is a credential reference like a kept key: the new row keeps it, with the same id; the check before
    saving sends what it holds; only the explicit removal drops it."""
    eg = _consent_env_row(quiet, srv.url, store_open=store_open)
    a = eg.list()[0]
    assert a.needs_consent and a.key_env == ENV_NAME and not a.key_stored
    checked = eg.check_before_save(srv.url, model="m", allow_external=True)          # the server answers only with the variable's key
    assert checked["ok"] is True, checked["words"]
    b = eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True)
    assert (b.id, b.key_env, b.key_stored, b.needs_consent, b.boundary) == (a.id, ENV_NAME, False, False, "outside")
    assert eg.list() == [b] and eg.key_state(b) == "readable"
    st = eg.model_status()
    assert st["selected"] == st["answering"] == a.id and st["problem"] is None
    assert eg.chat_model(eg.decide({"question"}, role="sidekick"), parts={}).complete("s", "u") == "ready"
    assert set(srv.auth) == {"Bearer " + KEY}
    # a variable that is not set for this run is still kept (the reference is the person's), and said as missing, never as no key
    unset = ModelEgress(quiet / "context", credentials=eg.credentials, environ={}, in_boundary=lambda u: False)
    c = unset.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True)
    assert (c.id, c.key_env) == (a.id, ENV_NAME) and unset.key_state(c) == "missing" and unset.model_status()["problem"] == "key_missing"
    # the explicit removal drops it (the API's forget_key); a new key or another variable replaces it
    d = eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True, forget_key=True)
    assert d.key_env == "" and not d.key_stored and eg.key_state(d) == "none_needed"
    e = eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True)                 # nothing to keep any more
    assert e.key_env == "" and not e.key_stored
    assert KEY not in json.dumps([r.public() for r in eg.list()])


def test_n_l8_the_browser_route_keeps_the_key_variable_on_confirm_again(quiet, srv, monkeypatch):
    """N-L8 through POST /api/model-egress with exactly what Settings › Models sends on Confirm again with the store open (redevops-projects
    v0.5.24 ContextPlaces.tsx confirmAgain + save: url, model, categories, roles, allow_external; no key, key_env, keep_key or forget_key):
    the test before saving passes with the variable's key, and the row keeps its id and variable. The remove box's forget_key drops it."""
    from tests._desktop_world import DesktopWorld
    from agentic_os.app import llm
    import shutil
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    seed = _consent_env_row(quiet / "seed", srv.url)
    w = DesktopWorld(quiet / "w", monkeypatch, apps=True)
    shutil.copytree(quiet / "seed" / "context", w.context_dir, dirs_exist_ok=True)
    monkeypatch.setattr(dc, "CREDENTIALS", seed.credentials)
    monkeypatch.setattr(llm, "_is_in_boundary_host", lambda *a, **k: False)
    monkeypatch.setenv(ENV_NAME, KEY)
    before = w.get("/api/model-egress").json()["endpoints"][0]
    assert before["needs_consent"] is True and before["key_env"] == ENV_NAME
    body = {"url": srv.url, "model": "m", "categories": CATS, "roles": ROLES, "allow_external": True}
    r = w.post("/api/model-egress", body)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["authorization"]["id"] == before["id"] and got["authorization"]["key_env"] == ENV_NAME
    ep = got["endpoints"][0]
    assert ep["key"] == "readable" and ep["usable"] is True and got["answering"] == before["id"] and "needs_consent" not in ep
    r = w.post("/api/model-egress", {**body, "forget_key": True, "save_anyway": True})
    assert r.status_code == 200 and r.json()["authorization"]["key_env"] == "" and r.json()["endpoints"][0]["key"] == "none_needed"
    assert KEY not in json.dumps(got) + r.text


@pytest.mark.parametrize("store_open", [True, False])
def test_n_l8_a_kept_key_variable_follows_the_https_rule_with_the_way_out(store_open, quiet, srv, monkeypatch):
    """N-L8 + F5: a key variable kept on Confirm again is refused for a plain-http address outside this computer's network, as a kept key is,
    by Authorize and by the check before saving; nothing is changed. Settings shows the remove box for a saved key only, so the words give the
    way that works for a variable (revoke, then authorize with no key), and following it works."""
    eg = _consent_env_row(quiet, srv.url, store_open=store_open)
    _http_outside(monkeypatch)
    a = eg.list()[0]
    refused = (f"{HTTPS_REQUIRED} Its key is read from the variable {ENV_NAME}. To keep this address without it, revoke this address in "
               "Settings › Models, then authorize it again with no key.")
    for call in (lambda: eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True),
                 lambda: eg.check_before_save(srv.url, model="m", allow_external=True)):
        with pytest.raises(ContextError) as e:
            call()
        assert e.value.code == "https_required" and e.value.message == refused, e.value.message
    assert eg.list() == [a] and srv.auth == []                                                  # nothing changed, nothing asked
    assert eg.revoke(a.id)
    b = eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True)
    assert not b.key_env and not b.key_stored and eg.model_status()["answering"] == b.id


@pytest.mark.parametrize("kind", ["kept_key", "key_env"])
@pytest.mark.parametrize("store_open", [True, False])
def test_w_n1_a_row_that_needs_consent_but_cannot_be_confirmed_with_its_key_says_the_way_that_works(kind, store_open, quiet, srv, monkeypatch):
    """W-N1 / N-L11: a needs-consent row at a plain-http address outside this computer's network with a kept key (or key variable) said
    "Confirm it again", and Confirm then always failed on the https rule: a dead end. Its status (the needs-consent words and remedy, the row's
    problem_words, and every surface built on them) now says that it cannot be confirmed with its key, and how it can: its https:// address,
    or without its key. The problem stays needs_consent and the row stays not selected, so Settings' "Allowed, not selected" pill (pinned UI,
    src/data/modelStatus.ts statusPill) is unchanged."""
    ctx, store = quiet / "context", quiet / "credentials"
    if kind == "kept_key":
        ModelEgress(ctx, credentials=_open(store), in_boundary=lambda u: True).authorize(srv.url, categories=CATS, model="m", roles=ROLES, key=KEY)
        eg = ModelEgress(ctx, credentials=_open(store) if store_open else _closed(store), in_boundary=lambda u: False)
    else:
        eg = _consent_env_row(quiet, srv.url, store_open=store_open)
    _http_outside(monkeypatch)
    a = eg.list()[0]
    assert a.needs_consent and eg.consent_blocked(a)
    if kind == "kept_key":
        step = f"tick “{REMOVE_KEY_BOX}” in Settings › Models, then Authorize this address again"
        step += "" if store_open else " (the box is shown while the app's credential store is open)"
        way = f"Use the server's https:// address in Settings › Models or, if the server needs no key, remove its saved key: {step}."
    else:
        way = ("Use the server's https:// address in Settings › Models or, if the server needs no key, revoke this address in Settings › Models, "
               "then authorize it again with no key.")
    remedy = ("It cannot be confirmed with its key: a key is sent only over https:// to an address outside this computer and its private "
              f"network. {way}")
    st = eg.model_status()
    e = st["endpoints"][a.id]
    assert (st["selected"], st["answering"], st["problem"], e["selected"], e["usable"], e["problem"]) == (None, None, "needs_consent", False,
                                                                                                         False, "needs_consent")
    assert st["remedy"] == remedy and st["words"].endswith(" until then. " + remedy) and "Confirm it again" not in st["words"], st["words"]
    assert e["problem_words"] == NEEDS_CONSENT + " " + remedy
    # every surface built on the status says the same way out
    view = cli.handle({"op": "status"}, egress=eg, credentials=eg.credentials)
    assert view["selected_remedy"] == remedy and view["endpoints"][0]["problem_words"] == e["problem_words"]
    assert view["endpoints"][0]["selected"] is False and view["endpoints"][0]["problem"] == "needs_consent"
    cfg = ic.InstallationConfig(egress=eg, state_dir=str(quiet / "state"))
    side = cfg.status()["models"]["problems"]["sidekick"]
    assert side.endswith(" until then. " + remedy) and "until you confirm it" not in side, side
    rows = ic.runtime_models(eg)
    assert rows[0]["state"] == "mut" and rows[0]["role"] == "fallback"
    assert rows[0]["detail"] == "Not used: it needs your confirmation again in Settings › Models. " + remedy
    lines = boot.app_model_lines(egress=eg, key_offered=True)
    assert "is allowed in Settings › Models, but it is not selected and cannot answer now." in lines[0] and remedy in lines[0], lines[0]
    # the device check's key line offers no store remedy either: opening the store would not make the row answer (a dead end, W-N1)
    assert not any("To read the saved key" in ln for ln in lines), lines
    reply = pa._with_model_setup({"text": "help"}, desktop=True, status=st)
    assert reply["text"].endswith(remedy) and reply["model_status"]["problem"] == "needs_consent"
    assert srv.auth == [] and KEY not in json.dumps([st, view, rows, lines])
    # the way out works (no new approval): without its key, it is confirmed and answers
    if kind == "kept_key" and store_open:
        b = eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True, forget_key=True)
    elif kind == "key_env":
        assert eg.revoke(a.id)
        b = eg.authorize(srv.url, categories=CATS, model="m", roles=ROLES, allow_external=True)
    else:
        return                                                         # the box is shown once the store is open (tested above)
    assert not b.key_stored and not b.key_env and eg.model_status()["answering"] == b.id


def test_w_n1_a_row_that_needs_consent_and_can_be_confirmed_still_says_confirm_it_again(quiet, srv, monkeypatch):
    """The words change only where Confirm again cannot work: a needs-consent row whose key may travel (or that has none) keeps "Confirm it
    again", and with two chosen rows of which one can be confirmed, so does the status."""
    eg = _consent_env_row(quiet, srv.url)                              # loopback: a key may travel there
    a = eg.list()[0]
    assert a.needs_consent and not eg.consent_blocked(a)
    st = eg.model_status()
    assert st["remedy"] == "Confirm it again in Settings › Models." and st["endpoints"][a.id]["problem_words"] == NEEDS_CONSENT


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_w_c7_the_closed_store_words_claim_no_saved_key(platform, monkeypatch):
    """W-C7: the closed store's words said "a key saved earlier cannot be read now (it is kept)" also when no key was ever saved. They now
    claim nothing about a saved key, on every platform."""
    monkeypatch.setattr("sys.platform", platform)
    words = dc.unavailable_words(platform)
    assert words.startswith("This app's credential store is not open, so a new key cannot be saved here, and any key saved earlier cannot be "
                            "read now (it stays saved). Open the app from its launcher window (Start & open); "), words
    assert "(it is kept)" not in words and "a key saved earlier" not in words
    assert dc.store_name(platform) in words


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_w_n2_the_launcher_says_a_key_mismatch_in_the_sidecars_words(platform):
    """W-N2: the launcher home now says when the key it handed over does not open the saved keys (credentials_key.rs key_mismatch, from the
    key check value beside them). Its words are the sidecar's (desktop_credentials key_mismatch_words / KEY_LOST_NOTHING_SAVED) on every
    platform, and its check value is the sidecar's (the same label, "v1:" and the HMAC-SHA256 hex)."""
    import re
    rs = (Path(__file__).resolve().parents[1] / "deploy" / "launcher" / "src-tauri" / "src" / "credentials_key.rs").read_text(encoding="utf-8")
    rs = rs.split("#[cfg(test)]\nmod tests")[0]
    assert f'const KEY_CHECK_LABEL: &[u8] = b"{dc._CHECK_LABEL.decode()}";' in rs
    assert 'let mut out = b"v1:".to_vec();' in rs and 'format!("{b:02x}")' in rs and dc._check_value(b"k").startswith(b"v1:")
    body = rs.split("pub fn key_mismatch(")[1].split("\nfn marker_words")[0]
    saved, nothing = [re.sub(r"\\\n\s*", "", m) for m in re.findall(r'format!\(\s*"((?:[^"\\]|\\.)*)"', body, re.S)]
    name, item = dc.store_name(platform), dc.store_item(platform)
    assert saved.replace("{STORE_NAME}", name).replace("{STORE_ITEM}", item) == dc.key_mismatch_words(platform)
    here = dc.store_name()
    assert (nothing.replace("{STORE_NAME}", here).replace("{KEY_CHECK_FILE}", dc.CHECK_FILE).replace("{}", "{root}")
            == dc.KEY_LOST_NOTHING_SAVED)


NOT_REMOVED = "It is not removed: once the app's credential store opens again, it is used without being entered again."


@pytest.mark.parametrize("state", ["inaccessible_locked", "inaccessible_key_mismatch"])
def test_n_d2_a_key_that_cannot_be_read_is_never_said_to_need_no_entering_again(state, quiet, srv, monkeypatch):
    """N-D2 (macOS DMG): with the app's keychain item missing or replaced, the saved keys cannot be opened until it is restored, yet every web
    surface said "It is kept: nothing needs to be entered again". The sidecar cannot tell that from a locked keychain, so the words are now true
    in both cases: the key is not removed, and it is used once the store opens again. The macOS remedy says that a missing or replaced item is
    not fixed by unlocking (as Windows' does)."""
    eg, _ = make_state(state, quiet, srv.url, monkeypatch=monkeypatch)
    st = eg.model_status()
    e = st["endpoints"][eg.list()[0].id]
    assert e["problem_words"] == f"Its key is saved, but it cannot be read now (the app's credential store is not open). {NOT_REMOVED}"
    side = ic.InstallationConfig(egress=eg, state_dir=str(quiet / "state")).status()["models"]["problems"]["sidekick"]
    assert side.endswith("The key is not removed: once the app's credential store opens again, it is used without being entered again."), side
    reply = pa._model_failure_reply(SimpleNamespace(reason="key_unavailable", detail={}), desktop=True, context=SimpleNamespace(egress=eg))
    assert "The key is not removed: once the app's credential store opens again, it is used without being entered again. Then ask again." in \
        reply["text"], reply["text"]
    for text in (e["problem_words"], side, reply["text"], st["words"]):
        assert "nothing needs to be entered again" not in text and "It is kept" not in text and "The key is kept" not in text, text
    js = (Path(__file__).resolve().parents[1] / "deploy" / "launcher" / "ui" / "app.js").read_text(encoding="utf-8")
    assert f'"Key: saved, but it cannot be read now. {NOT_REMOVED}"' in js and "nothing needs to be entered again" not in js


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_n_d8_a_closed_store_gives_one_remedy_where_a_saved_key_cannot_be_read(platform, quiet, srv, monkeypatch):
    """N-D8: Test, the check before saving (web and the launcher's Save) and Check this device said the closed store's own remedy ("Open the app
    from its launcher window (Start & open); if this stays, …") and then the platform's ("To read the saved key: press Start & open …"). They
    now give the reason and one remedy."""
    monkeypatch.setattr("sys.platform", platform)
    ctx, store = quiet / "context", quiet / "credentials"
    a = ModelEgress(ctx, credentials=_open(store)).authorize(srv.url, categories=["question"], model="m", key=KEY)
    eg = ModelEgress(ctx, credentials=_closed(store))
    remedy = dc.unavailable_remedy(platform)
    from agentic_os.model_egress import reading_remedy
    texts = [eg.test(a.id)["words"], eg.check_before_save(srv.url, model="m")["words"],
             boot.app_model_lines(egress=eg, key_offered=True)[1]]
    for text in texts:
        assert dc.UNAVAILABLE_REASON + " " + reading_remedy(remedy) in text, text
        assert "Open the app from its launcher window" not in text and text.count(reading_remedy(remedy)) == 1, text
    assert srv.auth == []


def test_n_d9_the_device_check_says_a_key_variable_is_set_for_this_app(quiet, srv, monkeypatch):
    """N-D9: Check this device said a key variable is set (or not) "for this check"; every other surface says "for this app"."""
    eg = _env_row(quiet, srv.url, environ={ENV_NAME: KEY})
    monkeypatch.setenv(ENV_NAME, KEY)
    assert boot.app_model_lines(egress=eg)[1].endswith(f"key: read from the variable {ENV_NAME}, which is set for this app.")
    monkeypatch.delenv(ENV_NAME)
    line = boot.app_model_lines(egress=ModelEgress(quiet / "context", credentials=eg.credentials, environ={}))[1]
    assert line.endswith(f"key: read from the variable {ENV_NAME}, which is not set for this app.") and "for this check" not in line
    assert KEY not in line


# ── B8-01 N-R round: N-R1 (Test of a consent-blocked row), N-R2 (no promise of use where another problem stays), N-R3 ───────────────
#: What a closed store's key line and words promise of a key whose only problem is the closed store (KEY_NOT_REMOVED): it is used once the store
#: opens. Never said of a row that cannot answer for another reason too (B8-01 N-R2).
PROMISE = "used without being entered again"
_ROOT = Path(__file__).resolve().parents[1]


def _consent_kept_row(root: Path, url: str, *, store_open: bool) -> ModelEgress:
    """A 0.1.11-era row: saved as inside with a kept key, read after the stricter rule made its address outside, so it needs confirming again."""
    ctx, store = root / "context", root / "credentials"
    ModelEgress(ctx, credentials=_open(store), in_boundary=lambda u: True).authorize(url, categories=CATS, model="m", roles=ROLES, key=KEY)
    return ModelEgress(ctx, credentials=_open(store) if store_open else _closed(store), in_boundary=lambda u: False)


@pytest.mark.parametrize("kind", ["kept_key", "key_env"])
@pytest.mark.parametrize("store_open", [True, False])
def test_n_r1_test_and_the_model_list_of_a_consent_blocked_row_give_the_way_that_works(kind, store_open, quiet, srv, monkeypatch):
    """N-R1: Test (web and the launcher's, both ModelEgress.test) and the model list of a row that needs confirming again returned only "…until
    you authorize it again, as an outside address if it is one" before looking at whether it can be confirmed with its key: for a row with a
    kept key or key variable at a plain-http outside address that is a refusal. They now say what its row says: why it cannot be confirmed with
    its key and the way that works (its https:// address, or without its key). Nothing is sent."""
    eg = _consent_kept_row(quiet, srv.url, store_open=store_open) if kind == "kept_key" else _consent_env_row(quiet, srv.url, store_open=store_open)
    _http_outside(monkeypatch)
    a = eg.list()[0]
    assert a.needs_consent and eg.consent_blocked(a)
    remedy = eg.consent_remedy(a)
    assert remedy.startswith("It cannot be confirmed with its key: a key is sent only over https:// to an address outside this computer and its "
                             "private network. Use the server's https:// address in Settings › Models or, if the server needs no key, "), remedy
    want = NEEDS_CONSENT + " " + remedy
    tested, listed = eg.test(a.id), eg.list_models(auth_id=a.id)
    assert (tested["ok"], tested["words"], listed["ok"], listed["words"]) == (False, want, False, want)
    # the launcher's Test and List models: the sidecar's model command
    t = cli.handle({"op": "test", "id": a.id}, egress=eg, credentials=eg.credentials)["test"]
    m = cli.handle({"op": "models", "id": a.id}, egress=eg, credentials=eg.credentials)
    assert (t["words"], m["words"]) == (want, want)
    assert eg.model_status()["endpoints"][a.id]["problem_words"] == want                  # the words of its row, said the same everywhere
    assert srv.auth == [] and KEY not in json.dumps([tested, listed, t, m])


def test_n_r1_a_row_that_needs_consent_and_can_be_confirmed_keeps_its_test_words(quiet, srv):
    """The Test words change only where Confirm again cannot work: a needs-consent row whose key may travel still says NEEDS_CONSENT alone."""
    eg = _consent_env_row(quiet, srv.url)                              # loopback: a key may travel there
    a = eg.list()[0]
    assert a.needs_consent and not eg.consent_blocked(a)
    assert eg.test(a.id)["words"] == NEEDS_CONSENT and eg.list_models(auth_id=a.id)["words"] == NEEDS_CONSENT and srv.auth == []


@pytest.mark.parametrize("state", ["https_kept_closed", "consent_kept_closed"])
def test_n_r2_nothing_promises_use_once_the_store_opens_for_a_row_that_cannot_answer_for_another_reason(state, quiet, srv, monkeypatch):
    """N-R2: the key line said "It is not removed: once the app's credential store opens again, it is used without being entered again." on a
    row whose key is not used when the store opens: one whose key may not travel to its address (https_required) and one that needs confirming
    again and cannot be confirmed with its key. The sidecar's words that make that promise (KEY_NOT_REMOVED in the row's problem_words,
    InstallationConfig.choice, the Sidekick failure reply) are given only for problem key_inaccessible, which such a row never has: none of
    them says it here. The launcher's key line now follows the rule of redevops-projects ContextPlaces.tsx keyWords."""
    if state == "https_kept_closed":
        eg, _ = make_state(state, quiet, srv.url, monkeypatch=monkeypatch)
    else:
        eg = _consent_kept_row(quiet, srv.url, store_open=False)
        _http_outside(monkeypatch)
    a = eg.list()[0]
    st = eg.model_status()
    e = st["endpoints"][a.id]
    assert e["key"] == "inaccessible" and e["problem"] == {"https_kept_closed": "https_required", "consent_kept_closed": "needs_consent"}[state]
    side = ic.InstallationConfig(egress=eg, state_dir=str(quiet / "state")).status()["models"]["problems"]["sidekick"]
    view = cli.handle({"op": "status"}, egress=eg, credentials=eg.credentials)
    texts = [e["problem_words"], st["words"], st["remedy"] or "", side, eg.test(a.id)["words"], json.dumps(view),
             pa._with_model_setup({"text": "help"}, desktop=True, status=st)["text"]]
    if state == "https_kept_closed":
        texts.append(pa._model_failure_reply(SimpleNamespace(reason="https_required", detail={}), desktop=True,
                                             context=SimpleNamespace(egress=eg))["text"])
    for text in texts:
        assert PROMISE not in text and "opens again" not in text, text
    assert srv.auth == [] and KEY not in json.dumps(texts)


def test_n_r2_the_launcher_key_line_promises_use_only_when_the_closed_store_is_the_only_problem():
    """N-R2, launcher half (app.js keyLine): the words of redevops-projects PR #112 (ContextPlaces.tsx keyWords). A saved key that cannot be
    read on a row with another problem (needs_consent, consent-blocked included, or https_required) says only that it is not removed; with
    problem key_inaccessible it keeps the full words (N-D2)."""
    js = (_ROOT / "deploy" / "launcher" / "ui" / "app.js").read_text(encoding="utf-8")
    body = js.split("const keyLine = (e, creds) => {")[1].split("\n  };")[0]
    assert 'const other = needsConsent(e) || (str(e.problem) !== "" && e.problem !== "key_inaccessible");' in body
    short = 'if (e.key === "inaccessible" && other) return "Key: saved, but it cannot be read now. It is not removed.";'
    full = f'if (e.key === "inaccessible") return "Key: saved, but it cannot be read now. {NOT_REMOVED}";'
    assert short in body and full in body and body.index(short) < body.index(full)


def test_n_r3_the_model_view_claims_a_saved_key_only_when_the_folder_holds_one():
    """N-R3 (the W-C7 rule, launcher side): the Model view's keychain-problem note said "a key saved earlier is kept" also when the app's
    folder holds no saved key. The launcher now adds `key_saved` (main.rs keys_saved) beside the keychain problem of every Model answer, and
    the page says nothing of a saved key when it is false."""
    src = _ROOT / "deploy" / "launcher" / "src-tauri" / "src"
    main = (src / "main.rs").read_text(encoding="utf-8")
    action = main.split("async fn model_action(")[1].split("\n}\n")[0]
    assert "spawn_blocking(keys_saved)" in action and "model_config::answer_saved(&out, problem.as_deref(), saved)" in action
    mc = (src / "model_config.rs").read_text(encoding="utf-8").split("#[cfg(test)]")[0]
    assert 'obj.insert("key_saved".to_string(), Value::Bool(saved));' in mc
    js = (_ROOT / "deploy" / "launcher" / "ui" / "app.js").read_text(encoding="utf-8")
    parse = js.split("const parseModel = (raw) => {")[1].split("\n  };")[0]
    assert ('modelShowError(str(res.keychain_problem) + " A new key cannot be saved until this is solved"\n'
            '        + (res.key_saved === false ? "." : "; a key saved earlier is kept."));') in parse
