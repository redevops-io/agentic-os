"""UIA-05: a Mac App Store user can set up the model that answers Sidekick.

* a key entered once is kept in the app's encrypted credential store (agentic_os/desktop_credentials.py), never in the endpoint file, the audit, an API
  answer or the launcher's `model` command output; it is sent only to its endpoint, only over https outside this computer and its private network;
* a model server on this computer (Ollama, LM Studio) is found on loopback and can be picked;
* "Test" makes one real minimal request and says what happened in plain words;
* the launcher's `model` command (agentic_os/desktop_model_cli.py) and the browser routes go through the same rules.

Every "server" here is a real local HTTP server on 127.0.0.1 that this test starts; nothing else is contacted (the default Ollama / LM Studio ports
are never probed: every detection call names its own servers).
"""
from __future__ import annotations

import base64
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agentic_os import desktop_credentials as dc
from agentic_os import desktop_model_cli as cli
from agentic_os import model_egress as me
from agentic_os.model_egress import ModelEgress
from agentic_os.user_context.model import ContextError

KEY = "sk-test-ZQ9-stored-key-0001"
STORE_KEY = bytes(range(1, 33))


class Server:
    """An OpenAI-compatible fake: records every request; `mode` chooses the answer."""

    def __init__(self, mode="ok", models=("fake-model-a", "fake-model-b")):
        self.requests, self.mode, self.models = [], mode, list(models)
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.requests.append(("GET", self.path, "", dict(self.headers)))
                if outer.mode == "garbage":
                    return self._raw(200, b"<html>not a model server</html>")
                self._send(200, {"object": "list", "data": [{"id": m, "object": "model"} for m in outer.models] + [{"id": "bad\nid"}, {"x": 1}]})

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
                outer.requests.append(("POST", self.path, body, dict(self.headers)))
                m = outer.mode
                if m == "ok":
                    return self._send(200, {"choices": [{"message": {"content": "ready"}, "finish_reason": "stop"}]})
                if m == "unauthorized":
                    return self._send(401, {"error": {"message": "bad key"}})
                if m == "missing":
                    return self._send(404, {"error": "no such model"})
                if m == "redirect":
                    self.send_response(307)
                    self.send_header("Location", outer.redirect_to)
                    self.send_header("content-length", "0")
                    self.end_headers()
                    return None
                if m == "empty":
                    return self._send(200, {"choices": [{"message": {"content": ""}}]})
                if m in ("thinking", "thinking_content"):           # still thinking when max_tokens ran out: no answer text yet
                    field = "reasoning" if m == "thinking" else "reasoning_content"
                    return self._send(200, {"choices": [{"message": {"content": None, field: "We need to reply with one word"},
                                                         "finish_reason": "length"}]})
                if m == "thinking_blank":
                    return self._send(200, {"choices": [{"message": {"content": None, "reasoning": "  "}, "finish_reason": "length"}]})
                if m == "own_temperature":         # Kimi K2.6: only its own temperature is accepted
                    if "temperature" in json.loads(body):
                        return self._send(400, {"error": {"message": "invalid temperature: only 1 is allowed for this model"}})
                    return self._send(200, {"choices": [{"message": {"content": "ready"}, "finish_reason": "stop"}]})
                if m == "bad_key_400":             # xAI: a refused key is a 400
                    return self._send(400, {"error": "Incorrect API key provided: xa***. You can obtain an API key from the console."})
                if m == "bad_request":
                    return self._send(400, {"error": {"message": "max_tokens is too large"}})
                return self._raw(200, b"<html>hello</html>")

            def _send(self, code, obj):
                self._raw(code, json.dumps(obj).encode(), "application/json")

            def _raw(self, code, raw, ctype="text/html"):
                self.send_response(code)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.redirect_to = ""

    @property
    def posts(self):
        return [r for r in self.requests if r[0] == "POST"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def srv():
    s = Server()
    yield s
    s.close()


@pytest.fixture
def creds(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "credentials"))
    assert c.open(STORE_KEY)
    return c


@pytest.fixture
def egress(tmp_path, creds):
    return ModelEgress(tmp_path / "context", credentials=creds)


def everything_on_disk(root: Path) -> str:
    out = []
    for p in root.rglob("*"):
        if p.is_file():
            out.append(p.read_bytes().decode("utf-8", "replace"))
    return "\n".join(out)


# ------------------------------------------------------------------------------------------------------------------ the address rule
@pytest.mark.parametrize("host,ok", [
    ("127.0.0.1", True), ("127.9.9.9", True), ("::1", True), ("localhost", True), ("LOCALHOST.", True), ("studio.local", True),
    ("10.1.2.3", True), ("172.16.0.1", True), ("172.31.255.255", True), ("192.168.1.20", True), ("169.254.1.1", True),
    ("fe80::1", True), ("fd00::1", True), ("::ffff:192.168.1.1", True),
    ("172.32.0.1", False), ("192.0.2.10", False), ("198.51.100.7", False), ("203.0.113.5", False), ("8.8.8.8", False),
    ("models.example.invalid", False), (".local", False), ("2001:db8::1", False), ("::ffff:8.8.8.8", False), ("", False),
])
def test_plain_http_is_allowed_only_for_this_computer_and_private_networks(host, ok):
    assert me.plain_http_allowed(host) is ok


# ------------------------------------------------------------------------------------------------------------------ a kept key
def test_a_key_is_kept_encrypted_used_at_the_moment_of_use_and_never_written_beside_the_endpoint(egress, creds, srv, tmp_path):
    a = egress.authorize(srv.url, categories=["question"], model="fake-model-a", key=KEY)
    assert a.key_stored is True and a.public()["key_stored"] is True and "key" not in a.public()
    assert creds.names() == [me.credential_name(a.id)] and creds.get(me.credential_name(a.id)) == KEY
    assert egress.chat_model(egress.decide({"question"}), parts={}).complete("s", "u") == "ready"
    assert srv.posts[-1][3]["Authorization"] == "Bearer " + KEY
    assert KEY not in everything_on_disk(tmp_path)                       # endpoint file, audit, the encrypted store: nowhere in clear
    assert egress.list()[0].key_stored is True                             # read back from the file


def test_without_the_credential_store_a_key_cannot_be_entered_and_the_words_say_why(tmp_path, srv):
    closed = dc.DesktopCredentials(str(tmp_path / "c"))
    eg = ModelEgress(tmp_path / "context", credentials=closed)
    with pytest.raises(ContextError) as e:
        eg.authorize(srv.url, categories=["question"], key=KEY)
    assert e.value.code == "credentials_unavailable" and KEY not in e.value.message and eg.list() == []
    assert eg.credentials_state()["available"] is False and eg.credentials_state()["store"] == ""


def test_a_store_started_with_another_key_refuses_the_save_and_says_the_key_differs(tmp_path, srv):
    """Release gate check 10.1: started with a different store key, the endpoint screen says why no key can be kept, and a save with a key
    is refused with those words; nothing is written under the wrong key."""
    first = dc.DesktopCredentials(str(tmp_path / "c"))
    assert first.open(bytes(range(1, 33)))
    other = dc.DesktopCredentials(str(tmp_path / "c"))
    assert other.open(bytes(range(201, 233))) is False
    eg = ModelEgress(tmp_path / "context", credentials=other)
    st = eg.credentials_state()
    # nothing was saved under the first key, so the words say how to start again (review N1 of #1187)
    assert st["available"] is False and st["problem"] == "key_mismatch" and st["words"] == dc.KEY_LOST_NOTHING_SAVED.format(root=str(tmp_path / "c"))
    with pytest.raises(ContextError) as e:
        eg.authorize(srv.url, categories=["question"], key=KEY)
    assert e.value.code == "credentials_unavailable" and e.value.message == st["words"] and eg.list() == []
    assert not list((tmp_path / "c").rglob("*.enc"))


@pytest.mark.parametrize("bad", ["two words", "line\nbreak", "tab\tkey", "x" * (me.MAX_KEY + 1)])
def test_a_key_that_is_not_a_key_is_refused_without_being_echoed(egress, srv, bad):
    with pytest.raises(ContextError) as e:
        egress.authorize(srv.url, categories=["question"], key=bad)
    assert e.value.code == "bad_key" and bad not in e.value.message


def test_a_key_or_a_variable_name_not_both(egress, srv):
    with pytest.raises(ContextError) as e:
        egress.authorize(srv.url, categories=["question"], key=KEY, key_env="MY_KEY")
    assert e.value.code == "bad_key"


@pytest.mark.parametrize("url,ok", [("http://198.51.100.7:8000", False), ("http://models.example.invalid", False),
                                    ("https://models.example.invalid", True), ("http://192.168.1.20:8000", True), ("http://127.0.0.1:9", True)])
def test_a_kept_key_travels_in_clear_only_inside_this_computer_or_its_private_network(egress, url, ok):
    try:
        egress.authorize(url, categories=["question"], key=KEY, allow_external=True)
        assert ok
    except ContextError as e:
        assert not ok and e.code == "https_required"
    # without a key the old rule is unchanged (the default desktop build's behaviour)
    egress.authorize(url, categories=["question"], allow_external=True)


def test_replacing_revoking_and_keeping_the_key(egress, creds, srv):
    a = egress.authorize(srv.url, categories=["question"], model="m", key=KEY)
    b = egress.authorize(srv.url, categories=["question", "knowledge"], model="m", keep_key=True)          # change what it may receive, keep the key
    # B8-01/S8: the replacing row takes over the old row's id, so the same credential item stays named; the key is not read or rewritten
    assert b.id == a.id and b.key_stored and creds.names() == [me.credential_name(b.id)] and creds.get(me.credential_name(b.id)) == KEY
    c = egress.authorize(srv.url, categories=["question"], model="m", key="sk-test-ZQ9-new-key")
    assert creds.names() == [me.credential_name(c.id)] and creds.get(me.credential_name(c.id)) == "sk-test-ZQ9-new-key"
    k = egress.authorize(srv.url, categories=["question"], model="m")                                    # no key given: the kept key stays (S8)
    assert k.id == c.id and k.key_stored and creds.get(me.credential_name(k.id)) == "sk-test-ZQ9-new-key"
    d = egress.authorize(srv.url, categories=["question"], model="m", forget_key=True)                   # removed only when asked to
    assert not d.key_stored and creds.names() == []
    e = egress.authorize(srv.url, categories=["question"], model="m", key=KEY)
    assert egress.revoke(e.id) is True and creds.names() == []


def test_a_kept_key_that_cannot_be_read_sends_nothing(tmp_path, srv):
    c1 = dc.DesktopCredentials(str(tmp_path / "c"))
    c1.open(STORE_KEY)
    ModelEgress(tmp_path / "context", credentials=c1).authorize(srv.url, categories=["question"], model="m", key=KEY)
    c2 = dc.DesktopCredentials(str(tmp_path / "c"))
    c2.open(bytes(range(50, 82)))                                          # a different Mac key: the file cannot be decrypted
    eg = ModelEgress(tmp_path / "context", credentials=c2)
    assert eg.chat_model(eg.decide({"question"}), parts={}).complete("s", "u") == ""
    t = eg.test(eg.list()[0].id)
    # the store stays closed (another key): entering the key again is not possible either, so the words say why and what to do
    assert t["ok"] is False and t["words"].startswith("The key kept for this address cannot be read now: ") and dc.KEY_MISMATCH in t["words"]
    assert srv.posts == []


# ------------------------------------------------------------------------------------------------------------------ Test
def test_test_says_in_words_whether_the_model_answered(egress, srv):
    a = egress.authorize(srv.url, categories=["question"], model="fake-model-a", key=KEY)
    t = egress.test(a.id)
    assert t["ok"] is True and t["words"].startswith("The model answered") and t["status"] == 200
    sent = json.loads(srv.posts[-1][2])
    assert sent["model"] == "fake-model-a" and sent["max_tokens"] <= 16 and sent["messages"][0]["content"] == "Reply with the single word: ready"
    assert srv.posts[-1][3]["Authorization"] == "Bearer " + KEY
    log = egress.audit_path.read_text()
    assert '"event": "test"' in log and KEY not in log and "ready" not in log.replace('"event": "test"', "")


@pytest.mark.parametrize("mode,words", [("unauthorized", "refused the key"), ("missing", "no such model"), ("garbage", "not like an OpenAI-compatible"),
                                        ("empty", "gave no text"), ("thinking_blank", "gave no text")])
def test_test_failures_are_plain_words(egress, mode, words):
    s = Server(mode=mode)
    try:
        a = egress.authorize(s.url, categories=["question"], model="m", key=KEY)
        t = egress.test(a.id)
        assert t["ok"] is False and words in t["words"] and KEY not in t["words"]
    finally:
        s.close()


@pytest.mark.parametrize("mode", ["thinking", "thinking_content"])
def test_a_reasoning_model_still_thinking_when_the_test_tokens_run_out_passes_the_test(egress, mode):
    """vLLM names a reasoning model's thinking "reasoning" (it was "reasoning_content"): the Test refused Muse-Glimmer-1.5-30B on vLLM 0.36,
    so the person could not save the model the qualification uses."""
    s = Server(mode=mode)
    try:
        a = egress.authorize(s.url, categories=["question"], model="glimmer", key=KEY)
        t = egress.test(a.id)
        assert t["ok"] is True and t["words"].startswith("The model answered"), t
    finally:
        s.close()


def test_a_model_that_takes_only_its_own_temperature_passes_the_test_as_sidekick_uses_it(egress):
    s = Server(mode="own_temperature")
    try:
        a = egress.authorize(s.url, categories=["question"], model="kimi-k2.6", key=KEY)
        t = egress.test(a.id)
        assert t["ok"] is True, t
        sent = [json.loads(p[2]) for p in s.posts]
        assert len(sent) == 2 and "temperature" in sent[0] and "temperature" not in sent[1]      # asked once more, without one, and only once
    finally:
        s.close()


@pytest.mark.parametrize("mode,words,tries", [("bad_key_400", "refused the key (HTTP 400)", 1), ("bad_request", "an error (HTTP 400)", 1)])
def test_a_400_is_named_a_key_problem_only_when_the_server_says_so(egress, mode, words, tries):
    s = Server(mode=mode)
    try:
        a = egress.authorize(s.url, categories=["question"], model="m", key=KEY)
        t = egress.test(a.id)
        assert t["ok"] is False and words in t["words"] and KEY not in t["words"] and len(s.posts) == tries, t
    finally:
        s.close()


def test_nothing_listening_and_an_unknown_id(egress):
    import socket
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    a = egress.authorize(f"http://127.0.0.1:{port}", categories=["question"], model="m")
    t = egress.test(a.id, timeout=3)
    assert t["ok"] is False and "Nothing answered" in t["words"]
    assert "not authorized" in egress.test("me_0000000000")["words"]


def test_a_redirect_is_reported_and_never_followed_with_the_key(egress, srv):
    other = Server()
    try:
        srv.mode, srv.redirect_to = "redirect", other.url + "/v1/chat/completions"
        a = egress.authorize(srv.url, categories=["question"], model="m", key=KEY)
        t = egress.test(a.id)
        assert t["ok"] is False and "not followed" in t["words"] and other.requests == []
    finally:
        other.close()


# ------------------------------------------------------------------------------------------------------------------ detection
def test_a_model_server_on_this_computer_is_found_and_its_models_listed(srv):
    garbage = Server(mode="garbage")
    try:
        import socket
        with socket.socket() as so:
            so.bind(("127.0.0.1", 0))
            silent = f"http://127.0.0.1:{so.getsockname()[1]}"
        res = me.detect_local([("Ollama", srv.url), ("LM Studio", garbage.url), ("Nothing", silent), ("Remote", "http://192.0.2.10:11434"),
                               ("Named", "http://localhost:1")], timeout=1.0)
        assert [{k: v for k, v in f.items() if k != "words"} for f in res["found"]] == [{"server": "Ollama", "url": srv.url, "models": ["fake-model-a", "fake-model-b"]}]
        assert srv.url in res["found"][0]["words"]                     # the address is shown for the person to confirm
        assert [c["server"] for c in res["checked"]] == ["Ollama", "LM Studio", "Nothing"]          # loopback IP addresses only
        assert [c["answered"] for c in res["checked"]] == [True, True, False]
        assert srv.requests[0][1] == "/v1/models" and "Authorization" not in srv.requests[0][3]
    finally:
        garbage.close()


# ------------------------------------------------------------------------------------------------------------------ the launcher's `model` command
def run(req, egress, creds, detect=None):
    return cli.handle(req, egress=egress, credentials=creds, **({"detect": detect} if detect else {}))


def test_the_model_command_sets_up_a_local_and_a_remote_model_and_never_prints_a_key(egress, creds, srv):
    st = run({"op": "status"}, egress, creds)
    assert st["ok"] and st["endpoints"] == [] and st["credentials"]["available"] is True and st["serving"] is None
    found = run({"op": "detect"}, egress, creds, detect=lambda: me.detect_local([("Ollama", srv.url)], timeout=1.0))
    assert found["found"][0]["models"] == ["fake-model-a", "fake-model-b"] and found["found"][0]["authorized"] == []
    local = run({"op": "authorize", "url": srv.url, "model": "fake-model-a", "categories": ["question", "knowledge"]}, egress, creds)
    assert local["ok"] and local["serving"] == local["authorization"]["id"] and local["authorization"]["boundary"] == "inside"
    found = run({"op": "detect"}, egress, creds, detect=lambda: me.detect_local([("Ollama", srv.url)], timeout=1.0))
    assert found["found"][0]["authorized"] == ["fake-model-a"]
    remote = run({"op": "authorize", "url": "https://models.example.invalid", "model": "m", "key": KEY, "categories": ["question"]}, egress, creds)
    assert remote == {"ok": False, "error": "external_not_allowed", "words": remote["words"]}
    remote = run({"op": "authorize", "url": "https://models.example.invalid", "model": "m", "key": KEY, "categories": ["question"],
                  "allow_external": True, "save_anyway": True}, egress, creds)            # nothing answers at a documentation address
    assert remote["ok"] and remote["authorization"]["key_stored"] is True and remote["authorization"]["boundary"] == "outside"
    tested = run({"op": "test", "id": local["authorization"]["id"]}, egress, creds)
    assert tested["test"]["ok"] is True
    gone = run({"op": "revoke", "id": remote["authorization"]["id"]}, egress, creds)
    assert gone["revoked"] is True and creds.names() == []
    assert remote["authorization"]["id"] not in [e["id"] for e in gone["endpoints"]]          # the answer shows the list after the change
    for answer in (st, found, local, remote, tested, gone):
        assert KEY not in json.dumps(answer)


def test_the_model_command_reads_one_request_line_and_opens_the_store_with_its_key(tmp_path, monkeypatch, srv):
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    monkeypatch.setattr(dc, "CREDENTIALS", c)
    eg = ModelEgress(tmp_path / "context")
    monkeypatch.setattr(cli, "_egress", lambda: eg)
    key = base64.urlsafe_b64encode(STORE_KEY).decode().rstrip("=")
    req = {"credentials_key": key, "op": "authorize", "url": srv.url, "model": "m", "key": KEY, "categories": ["question"]}
    out = io.StringIO()
    assert cli.cli([], stdin=io.BytesIO(json.dumps(req).encode() + b"\n"), out=out) == 0
    res = json.loads(out.getvalue())
    assert res["ok"] and res["authorization"]["key_stored"] and c.available and KEY not in out.getvalue() and key not in out.getvalue()
    for bad in (b"not json\n", b"{}\n", json.dumps({"op": "rm -rf"}).encode() + b"\n", b"x" * (cli.MAX_REQUEST + 2)):
        out = io.StringIO()
        assert cli.cli([], stdin=io.BytesIO(bad), out=out) == 2 and json.loads(out.getvalue())["error"] == "bad_request"
    out = io.StringIO()
    assert cli.cli(["--key", KEY], stdin=io.BytesIO(b""), out=out) == 2 and KEY not in out.getvalue()


def test_the_sidecar_entry_takes_the_model_command_without_arguments():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_sidecar_main_model", Path(__file__).resolve().parents[1] / "packaging" / "sidecar_main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.parse_args(["model"]) == ("model", ())
    assert mod.parse_args(["model", "--key=sk-x"])[0] == "error"
    assert mod.parse_args(["model", "--help"])[0] == "help"


# ------------------------------------------------------------------------------------------------------------------ the browser's routes
@pytest.fixture
def world(tmp_path, monkeypatch, creds):
    monkeypatch.setattr(dc, "CREDENTIALS", creds)
    import agentic_os.projects_api as pa
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    from tests._desktop_world import DesktopWorld
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def test_the_browser_can_enter_a_key_test_it_and_sidekick_uses_it(world, srv, tmp_path, monkeypatch):
    view = world.get("/api/model-egress").json()
    assert view["credentials"]["available"] is True
    r = world.post("/api/model-egress", {"url": srv.url, "model": "fake-model-a", "categories": ["question"], "key": KEY})
    assert r.status_code == 200, r.text
    body = r.json()
    a = body["authorization"]
    assert a["key_stored"] is True and KEY not in r.text and body["serving"] == a["id"]
    assert all(e.get("key_stored") is True for e in body["endpoints"])
    t = world.post(f"/api/model-egress/{a['id']}/test")
    assert t.status_code == 200 and t.json()["test"]["ok"] is True and KEY not in t.text
    world.post("/api/sidekick", {"ctx": {"section": "Applications"}, "text": "Please write a haiku about moss on old stones"})
    chats = [p for p in srv.posts if "haiku" in p[2]]
    assert len(chats) == 1 and chats[0][3]["Authorization"] == "Bearer " + KEY          # Sidekick asked the configured model, with its key
    assert KEY not in everything_on_disk(tmp_path)
    monkeypatch.setattr(me, "LOCAL_SERVERS", (("Ollama", srv.url),))
    loc = world.get("/api/model-egress/local").json()
    assert loc["found"][0]["authorized"] == ["fake-model-a"]
    assert world.delete(f"/api/model-egress/{a['id']}").json()["revoked"] is True


def test_the_browser_routes_refuse_a_key_where_no_store_is_open(tmp_path, monkeypatch, srv):
    closed = dc.DesktopCredentials(str(tmp_path / "closed"))
    monkeypatch.setattr(dc, "CREDENTIALS", closed)
    from tests._desktop_world import DesktopWorld
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    assert w.get("/api/model-egress").json()["credentials"]["available"] is False
    r = w.post("/api/model-egress", {"url": srv.url, "categories": ["question"], "key": KEY})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "credentials_unavailable" and KEY not in r.text
    assert w.post("/api/model-egress", {"url": srv.url, "categories": ["question"], "key_env": "MY_MODEL_KEY"}).status_code == 200


def test_only_the_person_may_test_or_list_local_servers(world, srv):
    from fastapi.testclient import TestClient
    from tests._desktop_world import BASE
    a = world.post("/api/model-egress", {"url": srv.url, "categories": ["question"]}).json()["authorization"]
    anon = TestClient(world.app, base_url=BASE, raise_server_exceptions=False)
    assert anon.post(f"/api/model-egress/{a['id']}/test").status_code in (401, 403)
    assert anon.get("/api/model-egress/local").status_code in (401, 403)
    assert srv.posts == []


def test_where_to_look_for_a_local_server_can_be_named_but_stays_on_this_computer(monkeypatch, srv):
    monkeypatch.delenv(me.LOCAL_SERVERS_ENV, raising=False)
    assert me.local_servers() == me.LOCAL_SERVERS
    monkeypatch.setenv(me.LOCAL_SERVERS_ENV, f"Mine={srv.url}; Far=http://192.0.2.10:11434 ;bad;Tls=https://127.0.0.1:1")
    assert me.local_servers() == (("Mine", srv.url), ("Far", "http://192.0.2.10:11434"))
    res = me.detect_local(timeout=1.0)
    assert [c["server"] for c in res["checked"]] == ["Mine"]                       # the remote address is never asked
    assert res["found"][0]["models"][:1] == ["fake-model-a"]
