"""Workstream B, part 1: one credential store in every desktop build, generic OpenAI-compatible endpoints, roles, and the boundary (TF-11).

* the launcher's key record may say which secret store of the operating system holds the key (Keychain, Credential Manager, Secret Service, a key
  file where there is none); the sidecar repeats that in words for the screens, and refuses a record that names anything else;
* a model server on this computer is FOUND only when ``/v1/models`` answers with a model list; an open port, an error page or another service's JSON
  is not one. The default places are the common ports of six servers, loopback only;
* the models an address serves are listed with a key that is used for that one request and kept nowhere; the key never travels in clear outside
  this computer and its private network;
* an endpoint may name who uses it (roles); a role needs its categories; the endpoint for a role prefers one that names it;
* documentation, benchmarking and reserved addresses are OUTSIDE the person's network (audit TF-11).

Every server here is a real local HTTP server on 127.0.0.1 that this test starts. Nothing else is contacted: the default ports are never probed.
"""
from __future__ import annotations

import base64
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentic_os import desktop_credentials as dc
from agentic_os import desktop_model_cli as cli
from agentic_os import model_egress as me
from agentic_os.app.llm import _is_in_boundary_host
from agentic_os.model_egress import ModelEgress
from agentic_os.user_context.model import ContextError

KEY = "sk-test-unified-0042-not-real"
STORE_KEY = bytes(range(7, 39))


def enc(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class Fake:
    """``GET /v1/models`` answers ``body`` (an object, or raw bytes) with ``status``; with ``need_key`` only for that bearer key."""

    def __init__(self, body=None, status=200, need_key=""):
        self.body = {"object": "list", "data": [{"id": "fake-a", "object": "model"}, {"id": "fake-b", "object": "model"}]} if body is None else body
        self.status, self.need_key, self.seen, self.posts = status, need_key, [], []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.seen.append((self.path, self.headers.get("Authorization", "")))
                if outer.need_key and self.headers.get("Authorization") != "Bearer " + outer.need_key:
                    return self._raw(401, b'{"error":"no"}')
                raw = outer.body if isinstance(outer.body, bytes) else json.dumps(outer.body).encode()
                self._raw(outer.status, raw)

            def do_POST(self):                  # the short chat request Save makes before it keeps an endpoint
                self.rfile.read(int(self.headers.get("content-length") or 0))
                outer.posts.append((self.path, self.headers.get("Authorization", "")))
                if outer.need_key and self.headers.get("Authorization") != "Bearer " + outer.need_key:
                    return self._raw(401, b'{"error":"no"}')
                self._raw(200, json.dumps({"choices": [{"message": {"role": "assistant", "content": "ready"}}]}).encode())

            def _raw(self, code, raw):
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fakes():
    made = []

    def make(**kw):
        f = Fake(**kw)
        made.append(f)
        return f
    yield make
    for f in made:
        f.close()


@pytest.fixture
def creds(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "credentials"))
    assert c.open(STORE_KEY, "secret-service")
    return c


@pytest.fixture
def egress(tmp_path, creds):
    return ModelEgress(tmp_path / "context", credentials=creds)


# ------------------------------------------------------------------------------------------------- the key record says which store
@pytest.mark.parametrize("kind", dc.STORE_KINDS)
def test_a_record_may_name_the_store_and_the_state_says_it_in_words(tmp_path, kind):
    line = json.dumps({"credentials_key": enc(STORE_KEY), "credentials_store": kind}).encode()
    assert dc.parse_record(line) == STORE_KEY and dc.parse_store(line) == kind
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    assert dc.feed(line + b"\n", c) is True
    st = c.state()
    assert st == {"available": True, "store": kind, "words": dc.STORE_WORDS[kind]}
    assert enc(STORE_KEY) not in json.dumps(st) and str(tmp_path) not in json.dumps(st)


def test_the_key_file_is_said_plainly_and_a_record_without_a_store_still_opens(tmp_path):
    assert "Anyone who can read your files can read these keys" in dc.STORE_WORDS["key-file"]
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    assert dc.feed(json.dumps({"credentials_key": enc(STORE_KEY)}).encode(), c) is True
    assert c.state()["available"] is True and c.state()["store"] == ""        # a 1.0.0 Store launcher does not say: nothing invented


@pytest.mark.parametrize("bad", ["keychain", "", 5, None, "KEY-FILE"])
def test_a_record_naming_another_store_is_refused(tmp_path, bad):
    line = json.dumps({"credentials_key": enc(STORE_KEY), "credentials_store": bad}).encode()
    assert dc.parse_record(line) is None and dc.parse_store(line) == ""
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    assert dc.feed(line, c) is True and c.available is False                 # meant as a key record, refused, not handed on
    assert dc.parse_record(json.dumps({"credentials_key": enc(STORE_KEY), "credentials_store": "key-file", "x": 1}).encode()) is None


def test_the_first_store_stays_with_the_first_key(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    assert c.open(STORE_KEY, "macos-keychain") and c.open(STORE_KEY, "key-file")
    assert c.state()["store"] == "macos-keychain"


def test_the_model_command_opens_the_store_with_the_named_kind_and_reports_it(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    eg = ModelEgress(tmp_path / "context", credentials=c)
    res = cli.handle({"credentials_key": enc(STORE_KEY), "credentials_store": "windows-credential-manager", "op": "status"}, egress=eg, credentials=c)
    assert res["ok"] and res["credentials"] == {"available": True, "store": "windows-credential-manager",
                                                "words": dc.STORE_WORDS["windows-credential-manager"]}
    assert set(res["roles"]) == set(me.ROLES)


def test_without_a_launcher_the_words_say_how_to_open_the_store_and_name_no_edition(tmp_path):
    from agentic_os import app_connections as ac
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    st = ModelEgress(tmp_path / "context", credentials=c).credentials_state()
    assert st["available"] is False and st["store"] == "" and "Mac App Store" not in st["words"]
    assert "Mac App Store version" not in ac._no_store_text() and "launcher" in ac._no_store_text()


# ------------------------------------------------------------------------------------------------- detection: a model list, not a port
def test_the_default_places_are_six_common_loopback_ports():
    ports = [int(base.rsplit(":", 1)[1]) for _, base in me.LOCAL_SERVERS]
    assert ports == [11434, 1234, 8080, 8000, 1337, 5000]
    assert all(base.startswith("http://127.0.0.1:") for _, base in me.LOCAL_SERVERS)


def test_only_an_answer_that_lists_models_is_a_model_server(fakes):
    real = fakes()
    health = fakes(body={"status": "ok", "data": "not a list"})
    page = fakes(body=b"<html>a web app</html>")
    empty = fakes(body={"object": "list", "data": []})
    error = fakes(status=500, body={"error": "x"})
    webapp = fakes(body={"data": [{"id": "invoice-17"}, {"id": "invoice-18"}]})                 # a dev web app's JSON with data[].id (review C-5)
    half = fakes(body={"object": "list", "data": [{"id": "x", "object": "invoice"}]})
    res = me.detect_local([("A", real.url), ("B", health.url), ("C", page.url), ("D", empty.url), ("E", error.url), ("A again", real.url + "/v1"),
                           ("W", webapp.url), ("H", half.url)], timeout=2.0)
    assert res["found"] == [{"server": "A", "url": real.url, "models": ["fake-a", "fake-b"],
                             "words": f"A model server answers at {real.url}. Use it only if you know what runs there: nothing is sent until you choose it."}]
    assert {c["server"]: c["answered"] for c in res["checked"]} == {"A": True, "B": True, "C": True, "D": True, "E": False, "A again": True, "W": True, "H": True}
    assert all(path == "/v1/models" and auth == "" for f in (real, health, page, empty, webapp, half) for path, auth in f.seen)


def test_an_address_the_person_typed_may_answer_a_looser_list(egress, fakes):
    """Only detection (nobody typed the address) needs the strict OpenAI shape; a list at an address the person typed counts as before."""
    loose = fakes(body={"data": [{"id": "served-model"}]})
    assert egress.list_models(url=loose.url)["models"] == ["served-model"]


# ------------------------------------------------------------------------------------------------- list the models of any address
def test_listing_the_models_of_an_address_uses_the_key_once_and_keeps_it_nowhere(egress, fakes, tmp_path):
    srv = fakes(need_key=KEY)
    assert egress.list_models(url=srv.url + "/v1", key=KEY) == {"ok": True, "models": ["fake-a", "fake-b"], "words": "The server lists 2 models."}
    assert srv.seen[-1] == ("/v1/models", "Bearer " + KEY)
    no_key = egress.list_models(url=srv.url)
    assert no_key["ok"] is False and "asks for a key" in no_key["words"] and no_key["models"] == []
    wrong = egress.list_models(url=srv.url, key="sk-wrong-one")
    assert "refused the key" in wrong["words"] and "sk-wrong-one" not in json.dumps(wrong)
    assert egress.list() == [] and not any(KEY in p.read_text(errors="replace") for p in tmp_path.rglob("*") if p.is_file())


def test_listing_through_an_authorized_endpoint_uses_its_kept_key(egress, fakes):
    srv = fakes(need_key=KEY)
    a = egress.authorize(srv.url, categories=["question"], model="fake-a", key=KEY)
    assert egress.list_models(auth_id=a.id)["models"] == ["fake-a", "fake-b"]
    assert egress.list_models(auth_id="me_0000000000")["ok"] is False


@pytest.mark.parametrize("body,status,words", [
    (b"<html>hello</html>", 200, "not with an OpenAI-compatible model list"),
    ({"object": "list", "data": []}, 200, "lists no model"),
    ({"error": "x"}, 404, "HTTP 404"),
])
def test_listing_failures_are_plain_words_and_show_nothing_the_server_said(egress, fakes, body, status, words):
    srv = fakes(body=body, status=status)
    res = egress.list_models(url=srv.url)
    assert words in res["words"] and res["models"] == [] and "hello" not in res["words"]


def test_a_key_never_travels_in_clear_outside_this_computer_and_its_network(egress):
    with pytest.raises(ContextError) as e:
        egress.list_models(url="http://192.0.2.10:8000", key=KEY)                # refused before anything is sent
    assert e.value.code == "https_required" and KEY not in e.value.message
    with pytest.raises(ContextError):
        egress.list_models(url="http://127.0.0.1:1/v1", key="two words")
    with pytest.raises(ContextError):
        egress.list_models(url="ftp://127.0.0.1:1")


def test_the_model_command_lists_models(egress, creds, fakes):
    srv = fakes()
    res = cli.handle({"op": "models", "url": srv.url}, egress=egress, credentials=creds)
    assert res == {"ok": True, "models": ["fake-a", "fake-b"], "words": "The server lists 2 models."}
    bad = cli.handle({"op": "models", "url": "http://192.0.2.10:8000", "key": KEY}, egress=egress, credentials=creds)
    assert bad["ok"] is False and bad["error"] == "https_required" and KEY not in json.dumps(bad)


# ------------------------------------------------------------------------------------------------- roles
def test_roles_are_kept_read_back_and_need_their_categories(egress, fakes):
    srv = fakes()
    a = egress.authorize(srv.url, categories=["question", "app_state"], model="fake-a", roles=["apps", "sidekick"])
    assert a.roles == ("sidekick", "apps") and egress.list()[0].roles == ("sidekick", "apps") and a.public()["roles"] == ["sidekick", "apps"]
    with pytest.raises(ContextError) as e:
        egress.authorize(srv.url, categories=["question"], model="fake-b", roles=["apps"])
    assert e.value.code == "bad_roles" and "records and figures" in e.value.message
    for bad in (["boss"], "apps", [5]):
        with pytest.raises(ContextError):
            egress.authorize(srv.url, categories=["question"], model="fake-c", roles=bad)


def test_the_endpoint_for_a_role_prefers_one_that_names_it(egress, fakes, monkeypatch):
    one, two = fakes(), fakes()
    ticks = [100.0]

    def clock():
        ticks[0] += 1.0
        return ticks[0]
    egress._clock = clock                                                     # noqa: SLF001
    plain = egress.authorize(one.url, categories=["question", "app_state"], model="a")
    named = egress.authorize(two.url, categories=["question", "app_state"], model="b", roles=["apps"])
    assert egress.for_role("apps").authorization.id == named.id
    # roles RESTRICT (review C-1): the apps-only endpoint never answers Sidekick; the one that names no role does
    assert egress.for_role("sidekick").authorization.id == plain.id
    planner = egress.authorize(one.url, categories=["question"], model="c", roles=["planner"])
    assert egress.for_role("planner").authorization.id == planner.id
    assert egress.for_role("sidekick").authorization.id == plain.id
    assert egress.decide({"question"}).authorization.id == planner.id          # the decision without a role is unchanged (most recent first)
    assert egress.for_role("nobody").permitted is False
    assert plain.id in {x.id for x in egress.list()}


def test_an_endpoint_named_for_other_roles_is_never_used_for_a_role_and_named_only_needs_the_name(egress, fakes):
    """Review C-1 / M-4: a planner-only endpoint never answers Sidekick (nor the Sidekick screens), a sidekick-only one is never the apps' endpoint,
    and ``named_only`` (copying a key elsewhere) takes only an endpoint that names the role."""
    srv = fakes()
    p = egress.authorize(srv.url, categories=["question"], model="p", roles=["planner"])
    d = egress.for_role("sidekick")
    assert d.permitted is False and "for Sidekick" in d.reason
    assert egress.decide({"question"}, role="sidekick").permitted is False
    assert cli.handle({"op": "status"}, egress=egress)["serving"] is None
    egress.revoke(p.id)
    s = egress.authorize(srv.url, categories=["question", "app_state"], model="s", roles=["sidekick"])
    assert egress.for_role("apps").permitted is False
    egress.revoke(s.id)
    unnamed = egress.authorize(srv.url, categories=["question", "app_state"], model="u")
    assert egress.for_role("apps").authorization.id == unnamed.id
    assert egress.for_role("apps", named_only=True).permitted is False
    named = egress.authorize(srv.url, categories=["app_state"], model="n", roles=["apps"])
    assert egress.for_role("apps", named_only=True).authorization.id == named.id


def test_a_change_is_told_to_listeners_and_a_failing_listener_changes_nothing(egress, fakes, monkeypatch, caplog):
    seen = []
    monkeypatch.setattr(ModelEgress, "_listeners", [])
    ModelEgress.on_change(lambda e: seen.append(len(e.list())))
    ModelEgress.on_change(lambda e: 1 / 0)
    import logging
    with caplog.at_level(logging.WARNING, logger="agentic_os.model_egress"):
        a = egress.authorize(fakes().url, categories=["question"], model="x")
        assert egress.revoke(a.id) is True and seen == [1, 0]
    # never silent (review C-2): logged by kind and audited, nothing of a value
    assert [r.getMessage() for r in caplog.records].count("a model-egress listener failed after a change: ZeroDivisionError") == 2
    events = [json.loads(line) for line in egress.audit_path.read_text().splitlines()]
    assert [e["error"] for e in events if e["event"] == "listener_failed"] == ["ZeroDivisionError", "ZeroDivisionError"]


# ------------------------------------------------------------------------------------------------- the boundary (TF-11)
@pytest.mark.parametrize("url,inside", [
    ("http://127.0.0.1:8000", True), ("http://[::1]:8000", True), ("http://10.2.3.4", True), ("http://172.20.1.1", True),
    ("http://192.168.7.7", True), ("http://169.254.3.3", True), ("http://[fd12::1]", True), ("http://[::ffff:10.0.0.1]", True),
    ("http://localhost:1234", True), ("http://studio.local", True),
    ("http://192.0.2.10:8000", False), ("http://198.51.100.7", False), ("http://203.0.113.5", False), ("http://0.0.0.0:8000", False),
    ("http://198.18.0.1", False), ("http://240.0.0.1", False), ("http://255.255.255.255", False), ("http://[2001:db8::1]", False),
    ("http://100.64.0.1", False), ("http://8.8.8.8", False), ("http://224.0.0.1", False), ("https://models.example.invalid", False),
])
def test_only_this_computer_and_private_networks_are_inside(monkeypatch, url, inside):
    monkeypatch.delenv("REDEVOPS_LLM_IN_BOUNDARY_HOSTS", raising=False)
    monkeypatch.delenv("REDEVOPS_LLM_SETTINGS_FILE", raising=False)
    assert _is_in_boundary_host(url) is inside


def test_a_documentation_address_needs_the_outside_consent(tmp_path, creds, monkeypatch):
    monkeypatch.delenv("REDEVOPS_LLM_IN_BOUNDARY_HOSTS", raising=False)
    eg = ModelEgress(tmp_path / "context", credentials=creds)                 # the real boundary check, not an injected one
    with pytest.raises(ContextError) as e:
        eg.authorize("http://192.0.2.10:8000", categories=["question"])
    assert e.value.code == "external_not_allowed"
    assert eg.authorize("http://192.0.2.10:8000", categories=["question"], allow_external=True).boundary == "outside"


# ------------------------------------------------------------------------------------------------- the browser route
@pytest.fixture
def world(tmp_path, monkeypatch, creds):
    monkeypatch.setattr(dc, "CREDENTIALS", creds)
    import agentic_os.projects_api as pa
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    from tests._desktop_world import DesktopWorld
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def test_the_browser_lists_models_says_where_keys_live_and_keeps_roles(world, fakes, tmp_path):
    srv = fakes(need_key=KEY)
    view = world.get("/api/model-egress").json()
    assert view["credentials"] == {"available": True, "store": "secret-service", "words": dc.STORE_WORDS["secret-service"]}
    assert set(view["roles"]) == set(me.ROLES)
    r = world.post("/api/model-egress/models", {"url": srv.url, "key": KEY})
    assert r.status_code == 200 and r.json()["models"] == ["fake-a", "fake-b"] and KEY not in r.text
    r = world.post("/api/model-egress/models", {"url": "http://192.0.2.10:8000", "key": KEY})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "https_required" and KEY not in r.text
    a = world.post("/api/model-egress", {"url": srv.url, "model": "fake-a", "categories": ["question"], "key": KEY, "roles": ["sidekick"]})
    assert a.status_code == 200 and a.json()["authorization"]["roles"] == ["sidekick"]
    assert world.post("/api/model-egress/models", {"id": a.json()["authorization"]["id"]}).json()["ok"] is True
    assert not any(KEY in p.read_text(errors="replace") for p in tmp_path.rglob("*") if p.is_file() and "credentials" not in p.parts)


def test_only_the_person_may_list_models(world, fakes):
    from fastapi.testclient import TestClient
    from tests._desktop_world import BASE
    srv = fakes()
    anon = TestClient(world.app, base_url=BASE, raise_server_exceptions=False)             # no session: nobody
    assert anon.post("/api/model-egress/models", json={"url": srv.url}).status_code in (401, 403) and srv.seen == []


# ------------------------------------------------------------------------------------------------- review follow-ups on the boundary and listing
def test_a_saved_inside_endpoint_that_is_now_outside_needs_consent_again(tmp_path, creds):
    """Review C-4: TF-11 applies to endpoints saved before it. One saved as inside at a documentation address is listed (so that it can be seen and
    revoked), marked, and not used, tested or listed for models until the person authorizes it again."""
    ctx = tmp_path / "context"
    eg = ModelEgress(ctx, credentials=creds, in_boundary=lambda u: True)                 # the old, looser rule
    old = eg.authorize("http://198.51.100.7:8000", categories=["question"], model="m")
    assert old.boundary == "inside"
    now = ModelEgress(ctx, credentials=creds)                                           # today's rule
    row = now.find(old.id)
    assert row.needs_consent is True and row.public()["needs_consent"] is True
    assert now.decide({"question"}).permitted is False and now.for_role("sidekick").permitted is False
    assert now.test(old.id)["words"] == me.NEEDS_CONSENT and now.list_models(auth_id=old.id)["words"] == me.NEEDS_CONSENT
    assert "needs_consent" not in (ctx / "model-egress.json").read_text()               # never written: always checked on read
    assert now.revoke(old.id) is True


def test_an_outside_address_is_asked_for_its_models_only_after_consent(egress, world, fakes):
    """Review C-6: listing the models of an address outside the trust boundary needs the same confirmation as authorizing it."""
    with pytest.raises(ContextError) as e:
        egress.list_models(url="https://198.51.100.9")
    assert e.value.code == "external_not_allowed"
    out = egress.list_models(url="https://198.51.100.9:1", allow_external=True, timeout=0.5)              # asked (nothing answers there)
    assert out["ok"] is False and out["models"] == []
    bad = cli.handle({"op": "models", "url": "https://198.51.100.9"}, egress=egress)
    assert bad["ok"] is False and bad["error"] == "external_not_allowed"
    r = world.post("/api/model-egress/models", {"url": "https://198.51.100.9"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "external_not_allowed"
    assert world.post("/api/model-egress/models", {"url": fakes().url}).json()["ok"] is True                    # inside: no confirmation needed
