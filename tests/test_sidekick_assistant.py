"""Sidekick's model-assisted fallback for out-of-FAQ questions: a model only CHOOSES among the app's curated help entries, by identifier. No network here:
the model is a fake ChatModel. (What a model can and cannot make appear on a screen is tested in tests/test_model_claims_structure.py and tests/test_model_claims_sidecar.py.)"""
from __future__ import annotations

from agentic_os import projects_api
from agentic_os.sidekick_assistant import (
    GroundedSidekick,
    OpenAICompatModel,
    SYSTEM_PROMPT,
    build_user_prompt,
    make_grounded_sidekick,
    sidekick_model_from_env,
)
from agentic_os.projects import app_state
from agentic_os.stack_knowledge import STACK_KNOWLEDGE


class _FakeModel:
    """Records the prompts it was given and returns a canned answer."""
    def __init__(self, reply: str):
        self.reply = reply
        self.system = None
        self.user = None
        self.calls = 0

    def complete(self, system: str, user: str) -> str:
        self.calls += 1
        self.system, self.user = system, user
        return self.reply


class _BoomModel:
    def complete(self, system: str, user: str) -> str:
        raise RuntimeError("model exploded")


BY_ID = {e.id: e for e in STACK_KNOWLEDGE}


# ── the seam ─────────────────────────────────────────────────────────────────────
def test_no_model_is_a_noop_fallback():
    assert GroundedSidekick(model=None).answer("anything at all?") is None


def test_the_answer_is_the_chosen_entrys_own_text_and_nothing_the_model_wrote():
    m = _FakeModel('Sure! Your tokens never reach the model, I promise.\n{"topics": ["secrets-to-model"], "answer": "Nothing is waiting."}')
    ga = GroundedSidekick(model=m).answer("in plain terms, could the AI leak my keys?")
    assert ga is not None and ga.via_model
    assert ga.text == BY_ID["secrets-to-model"].answer                  # the curated text, as the app wrote it
    assert "promise" not in ga.text and "Nothing is waiting" not in ga.text
    assert ga.sources == (BY_ID["secrets-to-model"].source,) and ga.entry_ids == ("secrets-to-model",) and ga.topic == BY_ID["secrets-to-model"].topic


def test_at_most_two_entries_in_the_apps_order_not_the_models():
    ids = [e.id for e in STACK_KNOWLEDGE]
    m = _FakeModel('{"topics": %s}' % str([ids[5], ids[1], ids[3]]).replace("'", '"'))
    ga = GroundedSidekick(model=m, context_window=65536, help_tokens=65536).answer("a question with several answers")   # every entry is offered
    assert ga.entry_ids == (ids[5], ids[1]) or ga.entry_ids == tuple(sorted((ids[5], ids[1]), key=ids.index))
    assert list(ga.entry_ids) == sorted(ga.entry_ids, key=ids.index) and len(ga.entry_ids) == 2


def test_prompt_offers_every_entry_by_identifier_and_asks_for_identifiers_only():
    prompt = build_user_prompt("where does my data go?", {"section": "Overview"})
    for e in STACK_KNOWLEDGE:
        assert f"[{e.id}]" in prompt
    assert "Overview" in prompt                                  # live context threaded in
    s = SYSTEM_PROMPT.lower()
    assert "json" in s and "identifiers" in s and "discarded" in s
    assert "@" not in s and "slack" not in s                     # the model is not asked to write anything, so it is not given a contact to quote


def test_an_answer_that_is_not_a_choice_is_nothing():
    for reply in ("I'm not certain about that — ask #agentic-apps on Slack.\nSOURCES: none", "Yes, that is fine.", "{\"topics\": []}", "{\"topics\": [\"no-such-entry\"]}",
                  "{\"topics\": \"credentials\"}", "[\"credentials\"]", "   "):
        assert GroundedSidekick(model=_FakeModel(reply)).answer("what's your parent company's stock ticker?") is None, reply


def test_model_error_never_breaks_the_reply():
    assert GroundedSidekick(model=_BoomModel()).answer("hello?") is None


# ── env wiring ───────────────────────────────────────────────────────────────────
def test_from_env_none_without_base_url():
    assert sidekick_model_from_env({}) is None
    assert make_grounded_sidekick({}).model is None


def test_from_env_builds_openai_compat_when_base_set():
    m = sidekick_model_from_env({"SIDEKICK_MODEL_BASE_URL": "http://127.0.0.1:8000/",
                                 "SIDEKICK_MODEL_NAME": "local-qwen"})
    assert isinstance(m, OpenAICompatModel)
    assert m.base_url == "http://127.0.0.1:8000" and m.model == "local-qwen"


def test_openai_compat_extracts_content_not_reasoning(monkeypatch):
    import io, json as _json, urllib.request

    class _Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    payload = {"choices": [{"message": {"role": "assistant",
                                        "reasoning_content": "thinking…",
                                        "content": "The final answer."}}]}

    def fake_urlopen(req, timeout=None):
        return _Resp(_json.dumps(payload).encode())

    monkeypatch.setattr("agentic_os.sidekick_assistant._urlopen", fake_urlopen)
    out = OpenAICompatModel("http://x:8000", "m").complete("sys", "user")
    assert out == "The final answer."          # reasoning_content is ignored


def test_openai_compat_returns_empty_on_error(monkeypatch):
    import urllib.request
    def boom(req, timeout=None):
        raise OSError("connection refused")
    monkeypatch.setattr("agentic_os.sidekick_assistant._urlopen", boom)
    assert OpenAICompatModel("http://x:8000", "m").complete("s", "u") == ""


# ── integration through sidekick_reply ─────────────────────────────────────────────
def test_confident_kb_match_does_not_call_the_model(monkeypatch):
    # a question the curated KB answers must NOT burn a model call — deterministic path wins
    monkeypatch.setattr(projects_api, "_SIDEKICK", GroundedSidekick(model=_BoomModel()))
    monkeypatch.setattr(projects_api, "_SIDEKICK_TRIED", True)
    r = projects_api.sidekick_reply({}, "how are my credentials handled?")
    assert r["topic"] == "Credentials" and "reference" in r["text"].lower()


def test_out_of_kb_question_uses_the_model_to_choose_a_help_entry(monkeypatch):
    m = _FakeModel('{"topics": ["pick-apps"]}')
    monkeypatch.setattr(projects_api, "_SIDEKICK", GroundedSidekick(model=m))
    monkeypatch.setattr(projects_api, "_SIDEKICK_TRIED", True)
    # a phrasing with no curated keyword hit → falls through to the assistant
    r = projects_api.sidekick_reply({}, "hey, is a google-only footprint a thing here?")
    assert r.get("topic") == BY_ID["pick-apps"].topic and r.get("grounded") is False and r.get("model_selected") is True
    assert BY_ID["pick-apps"].answer in r["text"] and r["provenance"]["class"] == "app_help"
    # not a question about what waits: no sentence about approvals (audit NEW-2), only the help lead and the entry
    assert "app_state" not in r and r["text"].startswith(app_state.HELP_PICKED) and "From this app," not in r["text"]
    assert m.calls == 1


def test_a_question_about_what_waits_still_gets_the_apps_sentence_first_on_the_help_path(monkeypatch):
    m = _FakeModel('{"topics": ["governance"]}')
    monkeypatch.setattr(projects_api, "_SIDEKICK", GroundedSidekick(model=m))
    monkeypatch.setattr(projects_api, "_SIDEKICK_TRIED", True)
    r = projects_api.sidekick_reply({}, "hey, can the queue of approvals wait till monday?")
    assert r.get("model_selected") is True and BY_ID["governance"].answer in r["text"]
    assert r["app_state"]["state"] == "unsupported" and r["text"].startswith("From this app, at ")   # a deployment with no reader says it cannot tell


def test_out_of_kb_without_model_keeps_generic_fallback(monkeypatch):
    monkeypatch.setattr(projects_api, "_SIDEKICK", GroundedSidekick(model=None))
    monkeypatch.setattr(projects_api, "_SIDEKICK_TRIED", True)
    r = projects_api.sidekick_reply({}, "hey, is a google-only footprint a thing here?")
    assert "governed Mission" in r["text"]                       # unchanged safe fallback
