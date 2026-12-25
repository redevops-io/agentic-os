"""A configured model endpoint is not an authorization. What leaves the app, and where, is decided by the person, per endpoint and per kind of content.

The "endpoint" here is a real local HTTP server that records every request, so each assertion is about what actually crossed the wire.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentic_os.model_egress import ModelEgress
from agentic_os.user_context.model import ContextError
from tests._desktop_world import DesktopWorld

OUT_OF_KB = "Please write a haiku about moss on old stones"


class Capture:
    def __init__(self, status=200, answer="A grounded answer.\nSOURCES: none"):
        self.requests, self.status, self.answer = [], status, answer
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.requests.append(("GET", self.path, "", dict(self.headers)))
                self._send(200, {"data": [{"id": "test-model"}]})

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
                outer.requests.append(("POST", self.path, body, dict(self.headers)))
                self._send(outer.status, {"choices": [{"message": {"content": outer.answer}}]})

            def _send(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def completions(self):
        return [r for r in self.requests if r[0] == "POST"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def model():
    c = Capture()
    yield c
    c.close()


@pytest.fixture
def w(tmp_path, monkeypatch, model):
    monkeypatch.setenv("SIDEKICK_MODEL_BASE_URL", model.url)               # CONFIGURED, as an operator or a hurried user might
    import agentic_os.projects_api as pa
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    return DesktopWorld(tmp_path, monkeypatch, apps=True, env={"SIDEKICK_MODEL_BASE_URL": model.url})


def ask(w, text=OUT_OF_KB):
    return w.post("/api/sidekick", {"ctx": {"section": "Applications"}, "text": text}).json()


def test_a_configured_endpoint_receives_nothing_until_the_person_authorizes_it(w, model):
    r = ask(w)
    assert model.requests == [] and "grounded" not in r                      # no call of any kind, not even the model-id lookup
    view = w.get("/api/model-egress").json()
    assert view["local_only"] is True and view["environment"] == [{"name": "SIDEKICK_MODEL_BASE_URL", "url": model.url,
                                                                   "state": "configured, not authorized: nothing is sent to it",
                                                                   "model": "", "key_env": ""}]          # names only, never a key (W-4)
    assert any(json.loads(l)["event"] == "refused" for l in w.app.state.user_context.egress.audit_path.read_text().splitlines())


def test_authorizing_for_the_question_sends_exactly_the_question_and_nothing_else_of_theirs(w, model):
    w.post("/api/context/entries", {"kind": "note", "text": "PRIVATE-NOTE-MARKER the board meets on Thursday"})
    w.post("/api/context/entries", {"kind": "term", "key": "ARR", "value": "PRIVATE-TERM-MARKER annual recurring revenue"})
    folder = w.folder("docs", {"plan.md": "PRIVATE-DOC-MARKER the plan"})
    w.register(folder)
    out = w.post("/api/model-egress", {"url": model.url, "categories": ["question"]})
    assert out.status_code == 200 and out.json()["authorization"]["boundary"] == "inside"
    r = ask(w)
    assert len(model.completions) == 1 and "A grounded answer" not in json.dumps(r)          # the model was asked; what it wrote (not a choice of an entry) is shown nowhere
    sent = model.completions[0][2]
    assert OUT_OF_KB in sent and "Applications" in sent
    assert not any(m in sent for m in ("PRIVATE-NOTE-MARKER", "PRIVATE-TERM-MARKER", "PRIVATE-DOC-MARKER", folder.name + "/plan.md"))


def test_revoking_stops_sending_on_the_very_next_question(w, model):
    a = w.post("/api/model-egress", {"url": model.url, "categories": ["question"]}).json()["authorization"]
    ask(w)
    assert len(model.completions) == 1
    assert w.delete(f"/api/model-egress/{a['id']}").json()["revoked"] is True
    ask(w)
    assert len(model.completions) == 1
    assert w.get("/api/model-egress").json()["local_only"] is True


def test_an_authorization_covers_only_the_kinds_of_content_it_names(w, model):
    egress = w.app.state.user_context.egress
    egress.authorize(model.url, categories=["question"])
    assert egress.decide({"question"}).permitted
    for need in ({"context"}, {"knowledge"}, {"question", "knowledge"}, {"app_state"}):
        d = egress.decide(need)
        assert not d.permitted and "no endpoint is authorized to receive" in d.reason
    assert not egress.decide(set()).permitted


def test_an_endpoint_outside_the_trust_boundary_needs_a_separate_explicit_confirmation(tmp_path):
    egress = ModelEgress(tmp_path)
    with pytest.raises(ContextError) as e:
        egress.authorize("https://api.example.com/v1", categories=["question"])
    assert e.value.code == "external_not_allowed"
    a = egress.authorize("https://api.example.com/v1", categories=["question"], allow_external=True, key_env="EXAMPLE_API_KEY")
    assert a.boundary == "outside" and a.key_env == "EXAMPLE_API_KEY" and egress.decide({"question"}).authorization.id == a.id
    # the boundary is CHECKED, not claimed: it cannot be argued into "inside"
    assert egress.list()[0].boundary == "outside"


def test_a_failure_never_falls_through_to_another_provider(tmp_path):
    inside, outside = Capture(status=500), Capture()
    try:
        egress = ModelEgress(tmp_path, in_boundary=lambda u: u == inside.url)
        egress.authorize(inside.url, categories=["question"])
        egress.authorize(outside.url, categories=["question"], allow_external=True)
        d = egress.decide({"question"})
        assert d.authorization.boundary == "inside"                                    # in-boundary first
        assert egress.chat_model(d, parts={}).complete("system", "user") == ""         # it failed: an empty answer, and the caller keeps its safe reply
        assert len(inside.completions) == 1 and outside.requests == []
    finally:
        inside.close()
        outside.close()


def test_a_key_is_a_variable_name_read_at_the_moment_of_use_and_never_stored(tmp_path, monkeypatch, model):
    egress = ModelEgress(tmp_path)
    with pytest.raises(ContextError) as e:
        egress.authorize(model.url, categories=["question"], key_env=("sk-" + "proj-AbCdEf0123456789AbCdEf0123456789"))
    assert e.value.code == "bad_key_env"
    egress.authorize(model.url, categories=["question"], key_env="MY_MODEL_KEY")
    monkeypatch.setenv("MY_MODEL_KEY", "the-key-value-xyz-DO-NOT-STORE")
    egress.chat_model(egress.decide({"question"}), parts={}).complete("s", "u")
    assert model.completions[0][3]["Authorization"] == "Bearer the-key-value-xyz-DO-NOT-STORE"
    assert "the-key-value-xyz-DO-NOT-STORE" not in egress.path.read_text() + egress.audit_path.read_text()


def test_the_audit_records_the_endpoint_sizes_and_a_digest_never_the_content(w, model):
    w.post("/api/model-egress", {"url": model.url, "categories": ["question"], "note": "my local model"})
    ask(w, OUT_OF_KB + " zebra-4471")
    log = w.app.state.user_context.egress.audit_path.read_text()
    events = [json.loads(l) for l in log.splitlines()]
    send = next(e for e in events if e["event"] == "send")
    assert send["categories"] == "question" and send["bytes"] > 0 and len(send["sha256"]) == 64 and send["boundary"] == "inside"
    assert "zebra-4471" not in log and "haiku" not in log
    assert [e["event"] for e in events][-2:] == ["send", "reply"]


@pytest.mark.parametrize("url", ["ftp://x/y", "http://user:pass@127.0.0.1:8000", "http://127.0.0.1:8000?key=abc", "http://127.0.0.1:8000#x", "not a url", "", "http://"])
def test_an_unsafe_or_malformed_address_is_refused(tmp_path, url):
    with pytest.raises(ContextError) as e:
        ModelEgress(tmp_path).authorize(url, categories=["question"])
    assert e.value.code == "bad_url"


def test_an_unreadable_settings_file_authorizes_nothing(w, model):
    egress = w.app.state.user_context.egress
    egress.authorize(model.url, categories=["question"])
    egress.path.write_text("{ not json")
    assert egress.list() == [] and egress.state() == "corrupt" and not egress.decide({"question"}).permitted
    ask(w)
    assert model.requests == []
    with pytest.raises(ContextError):
        egress.authorize(model.url, categories=["question"])


def test_only_the_person_can_authorize_an_endpoint(w, model):
    from fastapi.testclient import TestClient
    from tests._desktop_world import BASE
    agent = w.connect_agent(["projects.read", "sources.read"])
    anon = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    for headers in ({}, {"Authorization": f"Bearer {agent.token}"}):
        assert anon.post("/api/model-egress", json={"url": model.url, "categories": ["question"]}, headers=headers).status_code in (401, 403)
        assert anon.get("/api/model-egress", headers=headers).status_code in (401, 403)
    assert w.get("/api/model-egress").json()["endpoints"] == []


def test_a_hosted_deployment_keeps_the_model_its_operator_configured(monkeypatch, model):
    import agentic_os.projects_api as pa
    monkeypatch.setenv("SIDEKICK_MODEL_BASE_URL", model.url)
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    r = pa.sidekick_reply({}, OUT_OF_KB)                 # no installed-app context: the operator's configuration is the authorization, as before
    assert len(model.completions) == 1 and "A grounded answer" not in json.dumps(r)


def test_the_audited_model_passes_the_window_and_the_reply_budget_to_the_endpoint(tmp_path, model):
    """Sidekick sizes its prompt to the window the endpoint reports and caps the reply: both reach the real client through the audit wrapper."""
    egress = ModelEgress(tmp_path)
    egress.authorize(model.url, categories=["question"])
    cm = egress.chat_model(egress.decide({"question"}), parts={})
    assert isinstance(cm.context_window(), int) and cm.context_window() >= 0
    cm.max_tokens = 256
    assert cm.max_tokens == 256
    cm.complete("s", "u")
    assert json.loads(model.completions[-1][2])["max_tokens"] == 256
