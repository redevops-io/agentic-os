"""Sidekick's prompt fits the model's context window, and a model that fails is reported as failing.

The help set (about 15k tokens whole) is ranked against the question by Context Runtime and packed into what the window leaves once the
system instructions, the question, the chat overhead, the reply and a margin are counted. A model that cannot be reached, refuses the key,
does not have the model or overflows is reported with a reason; nothing generic is presented as the model's answer."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentic_os import projects_api
from agentic_os.sidekick_assistant import (HELP_TOKENS_MAX, MIN_ENTRY_TOKENS, SYSTEM_PROMPT, ContextTooSmall, GroundedSidekick, OpenAICompatModel,
                                           _WINDOWS, context_window_from_env, estimate_tokens, failure_reason, make_grounded_sidekick,
                                           plan_user_prompt, reply_tokens)
from agentic_os.stack_knowledge import knowledge

Q_LOCAL = "How do I connect a local model to Sidekick?"


class Model:
    """A chat model that answers from a script of (reply, last_call) pairs and records each prompt."""

    def __init__(self, *script, window: int = 0):
        self.script, self.window, self.users, self.max_tokens, self.last_call = list(script), window, [], 1024, {}

    def context_window(self) -> int:
        return self.window

    def complete(self, system: str, user: str) -> str:
        self.users.append(user)
        out, self.last_call = self.script.pop(0)
        return out


# ── the budget ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("window", [1024, 2048, 4096, 8192, 16384])
def test_the_prompt_and_the_reply_fit_the_window(window):
    p = plan_user_prompt(Q_LOCAL, {"section": "Settings"}, window=window)
    sent = estimate_tokens(SYSTEM_PROMPT) + estimate_tokens(p.user)
    assert sent + p.reserved_reply <= window, (sent, p.reserved_reply, window)
    assert p.reserved_reply == reply_tokens(window) and p.shown and p.ranked_by in ("context-runtime", "word-overlap")
    assert Q_LOCAL in p.user and "Settings" in p.user                               # the question and where the person is: always whole


def test_a_larger_window_shows_more_and_the_most_relevant_entries_come_first():
    small, large = plan_user_prompt(Q_LOCAL, None, window=2048), plan_user_prompt(Q_LOCAL, None, window=4096)
    assert len(small.shown) < len(large.shown) and set(small.shown) <= set(large.shown) and small.shown[:3] == large.shown[:3]
    assert {"set-up-model", "model-locality"} <= set(small.shown)
    assert len(small.shown) + len(small.omitted) == len(knowledge())


def test_a_large_window_still_gets_only_the_top_entries():
    p = plan_user_prompt(Q_LOCAL, None, window=262144)
    assert p.budget == HELP_TOKENS_MAX and 4 <= len(p.shown) < len(knowledge()) and p.shown[0] == "set-up-model"
    assert estimate_tokens(p.user) < HELP_TOKENS_MAX + 400


def test_every_entry_is_offered_when_the_deployment_allows_that_much():
    p = plan_user_prompt(Q_LOCAL, None, window=65536, help_tokens=65536)
    assert not p.omitted and set(p.shown) == {e.id for e in knowledge()}


def test_the_curated_keywords_find_an_entry_the_wording_alone_would_not():
    assert plan_user_prompt("how do i unseal", None, window=2048).shown[0] == "vault-sealed"


def test_a_window_too_small_for_one_entry_sends_nothing():
    with pytest.raises(ContextTooSmall) as e:
        plan_user_prompt(Q_LOCAL, None, window=400)
    assert e.value.needed > 400
    c = GroundedSidekick(model=Model(window=400)).consult(Q_LOCAL)
    assert c.status == "failed" and c.reason == "context_too_small" and c.answer is None


def test_history_and_tools_are_counted_against_the_same_window():
    bare = plan_user_prompt(Q_LOCAL, None, window=2048)
    busy = plan_user_prompt(Q_LOCAL, None, window=2048, history=["x " * 300], tools=["y " * 150])
    assert busy.budget < bare.budget and len(busy.shown) <= len(bare.shown)
    assert busy.budget >= MIN_ENTRY_TOKENS


# ── asking the model ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_reply_budget_is_passed_to_the_model():
    m = Model(('{"topics": ["set-up-model"]}', {"reason": "ok"}), window=2048)
    c = GroundedSidekick(model=m).consult(Q_LOCAL)
    assert c.status == "answered" and c.answer.entry_ids == ("set-up-model",) and m.max_tokens == reply_tokens(2048)
    assert c.detail["window"] == 2048 and c.detail["ranked_by"] and c.detail["omitted"] > 0


def test_an_overflowing_prompt_is_asked_again_with_half_of_what_was_sent():
    m = Model(("", {"reason": "context_overflow", "http_status": 400}), ('{"topics": ["model-locality"]}', {"reason": "ok"}), window=8192)
    c = GroundedSidekick(model=m).consult(Q_LOCAL)
    first = plan_user_prompt(Q_LOCAL, None, window=8192)
    assert c.status == "answered" and [a["window"] for a in c.detail["attempts"]] == [8192, (first.estimated_prompt_tokens + first.reserved_reply) // 2]
    assert len(m.users[1]) < len(m.users[0]) / 1.5


def test_the_model_chooses_only_among_the_entries_it_was_shown():
    small = plan_user_prompt(Q_LOCAL, None, window=1024)
    hidden = next(i for i in small.omitted)
    m = Model((json.dumps({"topics": [hidden]}), {"reason": "ok"}), window=1024)
    c = GroundedSidekick(model=m).consult(Q_LOCAL)
    assert c.status == "no_match" and c.answer is None


@pytest.mark.parametrize("last_call,reason", [
    ({"reason": "unreachable"}, "unreachable"), ({"reason": "timeout"}, "timeout"), ({"reason": "http_401"}, "credentials"),
    ({"reason": "http_403"}, "credentials"), ({"reason": "http_404"}, "model_not_found"), ({"reason": "http_429"}, "rate_limited"),
    ({"reason": "http_503"}, "server_error"), ({"reason": "key_unavailable"}, "key_unavailable"), ({"reason": "length"}, "unusable_reply"),
])
def test_a_failing_model_is_a_failure_with_its_reason(last_call, reason):
    assert failure_reason(last_call) == reason
    c = GroundedSidekick(model=Model(("", last_call), window=4096)).consult(Q_LOCAL)
    assert c.status == "failed" and c.reason == reason and c.answer is None


# ── what the person sees ─────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture()
def hosted(monkeypatch):
    def use(sk):
        monkeypatch.setattr(projects_api, "_SIDEKICK", sk)
        monkeypatch.setattr(projects_api, "_SIDEKICK_TRIED", True)
    return use


def test_a_failed_model_is_said_plainly_and_nothing_is_presented_as_its_answer(hosted):
    hosted(GroundedSidekick(model=Model(("", {"reason": "http_401", "http_status": 401}), window=4096)))
    r = projects_api.sidekick_reply({}, "zzqx an unusual question about nothing", None, None)
    assert r["model_status"] == {"configured": True, "consulted": True, "failed": "credentials"}
    assert r["model_error"]["reason"] == "credentials" and "No answer was made up" in r["text"] and not r.get("model_selected")


def test_without_a_model_the_reply_says_how_to_configure_one(hosted):
    hosted(None)
    r = projects_api.sidekick_reply({}, "zzqx an unusual question about nothing", None, None)
    assert r["model_status"] == {"configured": False} and "SIDEKICK_MODEL_BASE_URL" in r["text"]


def test_an_answer_says_how_much_help_the_model_saw(hosted):
    q = "zzqx an unusual question about nothing"
    first = plan_user_prompt(q, None, window=2048).shown[0]                 # an entry the model is shown for this question
    hosted(GroundedSidekick(model=Model((json.dumps({"topics": [first]}), {"reason": "ok"}), window=2048)))
    r = projects_api.sidekick_reply({}, q, None, None)
    assert r["model_selected"] is True and r["model_selection"]["entries"] == [first]
    assert r["model_context"]["window"] == 2048 and r["model_context"]["omitted"] > 0


def test_the_hosted_window_comes_from_the_environment():
    assert context_window_from_env({"SIDEKICK_MODEL_CONTEXT_WINDOW": "4096"}) == 4096
    assert context_window_from_env({"SIDEKICK_MODEL_CONTEXT_WINDOW": "lots"}) == 0
    sk = make_grounded_sidekick({"SIDEKICK_MODEL_BASE_URL": "http://127.0.0.1:9", "SIDEKICK_MODEL_CONTEXT_WINDOW": "3000"})
    assert sk.context_window == 3000 and sk.model is not None


# ── a real HTTP endpoint ─────────────────────────────────────────────────────────────────────────────────────────────────────
class _Server:
    def __init__(self, *, models=None, props=None, chat_status=200, chat_body=None):
        cfg = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path == "/v1/models" and cfg.models is not None:
                    return self._send(200, cfg.models)
                if self.path == "/props" and cfg.props is not None:
                    return self._send(200, cfg.props)
                self._send(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                cfg.prompts.append(json.loads(self.rfile.read(n)))
                if self.path == "/v1/chat/completions":
                    return self._send(cfg.chat_status, cfg.chat_body)
                self._send(404, {"error": "not found"})

        self.models, self.props, self.chat_status, self.chat_body, self.prompts = models, props, chat_status, chat_body, []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture()
def server():
    made = []

    def make(**kw):
        made.append(_Server(**kw))
        return made[-1]
    _WINDOWS.clear()
    yield make
    for s in made:
        s.close()
    _WINDOWS.clear()


def test_the_window_is_read_from_the_models_list(server):
    s = server(models={"data": [{"id": "glimmer", "max_model_len": 3072}, {"id": "other", "max_model_len": 131072}]})
    assert OpenAICompatModel(s.url, "glimmer").context_window() == 3072


def test_another_models_window_is_never_used(server):
    s = server(models={"data": [{"id": "a", "context_length": 131072}, {"id": "b", "context_length": 65536}]})
    assert OpenAICompatModel(s.url, "glimmer").context_window() == 0


def test_llama_cpps_served_window_is_read_and_its_trained_window_is_not(server):
    s = server(models={"data": [{"id": "m", "meta": {"n_ctx": 8192, "n_ctx_train": 32768}}]})
    assert OpenAICompatModel(s.url, "m").context_window() == 8192


def test_a_local_llama_cpp_server_reports_its_served_window(server):
    s = server(models={"data": [{"id": "m"}]}, props={"default_generation_settings": {"n_ctx": 8192}, "n_ctx": 8192})
    assert OpenAICompatModel(s.url, "m").context_window() == 8192


def test_an_overflow_is_recognised_and_the_next_attempt_is_smaller(server):
    s = server(models={"data": [{"id": "m", "max_model_len": 8192}]}, chat_status=400,
               chat_body={"error": {"message": "the request exceeds the available context size, try increasing it"}})
    m = OpenAICompatModel(s.url, "m")
    c = GroundedSidekick(model=m).consult(Q_LOCAL)                      # this server overflows whatever it is sent
    assert c.status == "failed" and c.reason == "context_too_small"
    windows = [a["window"] for a in c.detail["attempts"]]
    assert windows[0] == 8192 and windows[-1] == 1024 and all(a > b for a, b in zip(windows, windows[1:]))
    sizes = [len(p["messages"][1]["content"]) for p in s.prompts]
    assert len(sizes) == len(windows) >= 2 and all(a > b for a, b in zip(sizes, sizes[1:]))
    assert all(p["max_tokens"] <= 2048 for p in s.prompts)


def test_a_refused_key_and_an_unknown_model_are_told_apart(server):
    s = server(models={"data": [{"id": "m", "max_model_len": 4096}]}, chat_status=401, chat_body={"error": "bad key"})
    assert GroundedSidekick(model=OpenAICompatModel(s.url, "m", api_key="k")).consult(Q_LOCAL).reason == "credentials"
    s2 = server(models={"data": [{"id": "m", "max_model_len": 4096}]}, chat_status=404, chat_body={"error": "model not found"})
    assert GroundedSidekick(model=OpenAICompatModel(s2.url, "m")).consult(Q_LOCAL).reason == "model_not_found"


def test_an_endpoint_that_is_not_there_is_unreachable(server):
    s = server()
    url = s.url
    s.close()
    c = GroundedSidekick(model=OpenAICompatModel(url, "m", timeout=2)).consult(Q_LOCAL)
    assert c.status == "failed" and c.reason in ("unreachable", "timeout")


def test_a_thinking_model_cut_at_the_limit_is_asked_for_low_effort_and_that_is_remembered(server):
    """vLLM with a reasoning parser ignores the template switch but honours reasoning_effort (measured on Muse-Glimmer-1.5-30B)."""
    from agentic_os import sidekick_assistant as sa
    sa._NO_THINKING.clear()
    sa._THINKING_OFF.clear()
    s = server(models={"data": [{"id": "m", "max_model_len": 8192}]}, chat_body={})
    replies = iter([{"choices": [{"finish_reason": "length", "message": {"content": None}}], "usage": {"completion_tokens": 2048}},
                    {"choices": [{"finish_reason": "stop", "message": {"content": '{"topics": ["set-up-model"]}'}}], "usage": {"completion_tokens": 40}},
                    {"choices": [{"finish_reason": "stop", "message": {"content": '{"topics": ["set-up-model"]}'}}], "usage": {"completion_tokens": 40}}])
    s.chat_body = None
    orig = s.httpd.RequestHandlerClass.do_POST

    def do_post(self):
        s.chat_body = next(replies)
        orig(self)
    s.httpd.RequestHandlerClass.do_POST = do_post
    try:
        m = OpenAICompatModel(s.url, "m")
        assert GroundedSidekick(model=m).consult(Q_LOCAL).status == "answered" and m.last_call["calls"] == 2
        assert "reasoning_effort" not in s.prompts[0] and s.prompts[1]["reasoning_effort"] == "low"
        GroundedSidekick(model=m).consult(Q_LOCAL)
        assert s.prompts[2]["reasoning_effort"] == "low" and m.last_call["calls"] == 1      # remembered: asked with low effort at once
    finally:
        sa._NO_THINKING.clear()
        sa._THINKING_OFF.clear()


def test_a_key_refused_with_a_400_is_a_key_problem(server):
    """xAI answers a wrong key with 400 "Incorrect API key provided" (measured 2026-12-22): the reply must say the key, not that the request was refused."""
    s = server(models={"data": [{"id": "m", "max_model_len": 4096}]}, chat_status=400,
               chat_body={"code": "invalid-argument", "error": "Incorrect API key provided. You can obtain an API key from the console."})
    c = GroundedSidekick(model=OpenAICompatModel(s.url, "m", api_key="k")).consult(Q_LOCAL)
    assert c.status == "failed" and c.reason == "credentials"


def test_a_model_that_takes_only_its_own_temperature_is_asked_again_without_one_and_that_is_remembered(server):
    """Kimi K2.6 answers 400 "invalid temperature: only 1 is allowed for this model" to 0.1, and answers without a temperature (measured 2026-12-22)."""
    from agentic_os import sidekick_assistant as sa
    sa._NO_TEMPERATURE.clear()
    s = server(models={"data": [{"id": "m", "max_model_len": 8192}]})
    ok = {"choices": [{"finish_reason": "stop", "message": {"content": '{"topics": ["set-up-model"]}'}}], "usage": {"completion_tokens": 40}}
    orig = s.httpd.RequestHandlerClass.do_POST

    def do_post(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n))
        s.prompts.append(body)
        if "temperature" in body and body["temperature"] != 1:
            return self._send(400, {"error": {"message": "invalid temperature: only 1 is allowed for this model", "type": "invalid_request_error"}})
        self._send(200, ok)
    s.httpd.RequestHandlerClass.do_POST = do_post
    try:
        m = OpenAICompatModel(s.url, "m")
        c = GroundedSidekick(model=m).consult(Q_LOCAL)
        assert c.status == "answered" and m.last_call["calls"] == 2
        assert s.prompts[0]["temperature"] == 0.1 and "temperature" not in s.prompts[1]
        GroundedSidekick(model=m).consult(Q_LOCAL)
        assert "temperature" not in s.prompts[2] and m.last_call["calls"] == 1      # remembered: asked without a temperature at once
        assert OpenAICompatModel(s.url, "other").temperature == 0.1                   # remembered for this model only
    finally:
        s.httpd.RequestHandlerClass.do_POST = orig
        sa._NO_TEMPERATURE.clear()


def test_a_request_refused_for_another_reason_is_not_asked_again(server):
    from agentic_os import sidekick_assistant as sa
    sa._NO_TEMPERATURE.clear()
    s = server(models={"data": [{"id": "m", "max_model_len": 4096}]}, chat_status=400, chat_body={"error": {"message": "unsupported field: foo"}})
    m = OpenAICompatModel(s.url, "m")
    c = GroundedSidekick(model=m).consult(Q_LOCAL)
    assert c.status == "failed" and c.reason == "refused" and m.last_call["calls"] == 1 and not sa._NO_TEMPERATURE


def test_a_qualification_in_which_an_endpoint_never_answers_fails(tmp_path, monkeypatch):
    from qualification.sidekick import qualify_models as qm
    rows = {"a": [{"endpoint": "a", "model": "x", "window": 4096, "status": "answered", "reason": "", "correct": True, "expected_shown": True, "seconds": 1,
                   "prompt_tokens": 10}],
            "b": [{"endpoint": "b", "model": "y", "window": 4096, "status": "failed", "reason": "credentials", "correct": False, "expected_shown": True,
                   "seconds": 1, "prompt_tokens": 0}]}
    monkeypatch.setattr(qm, "qualify", lambda ep, windows, timeout: rows[ep["name"]])
    out = tmp_path / "e.json"
    assert qm.main(["--endpoint", "a=http://127.0.0.1:9,x", "--out", str(out)]) == 0
    assert qm.main(["--endpoint", "a=http://127.0.0.1:9,x", "--endpoint", "b=http://127.0.0.1:9,y", "--out", str(out)]) == 1
    assert json.loads(out.read_text())["rows"][1]["reason"] == "credentials"      # the evidence is still written
