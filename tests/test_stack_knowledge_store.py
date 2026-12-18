"""Sidekick's curated answers in the Mac App Store build: only answers that are true of the Store app are offered or given.

The Store sidecar marks itself (AGENTIC_OS_DISTRIBUTION=mas, its PyInstaller runtime hook); every other build keeps all the entries,
unchanged. Build-3 audit of the Store build: asked "How are my keys kept?", Sidekick described the server product (a consent screen,
the CredentialBroker, the deployment's connect layer), and the "what can I ask" menu offered Vault, Kubernetes and operator answers."""
from __future__ import annotations

import json
import re

import pytest

from agentic_os import stack_knowledge as sk
from agentic_os.sidekick_assistant import GroundedSidekick, build_user_prompt

#: the server product's words, listed here on their own (not taken from the module), so the module's filter is tested, not trusted
SERVER_WORDS = re.compile(r"deployment|deployed|credential ?broker|connect layer|consent screen|consent flow|\boperator|\bvault\b|kubernetes|"
                          r"kubectl|\bhelm\b|cluster|self-?host|tenant|your infrastructure|oauth|redevops-connectors|#agentic-apps|"
                          r"not shipped|on the roadmap|planned", re.I)


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")


@pytest.fixture
def default(monkeypatch):
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)


def _readable(e: sk.KnowledgeEntry) -> str:
    return "\n".join((e.question, e.answer, e.detail, e.source))


def test_every_answer_the_store_build_offers_or_gives_is_free_of_the_server_product(store):
    entries = sk.knowledge()
    assert entries and {e.id for e in entries} == set(sk.STORE_ANSWERS)
    for e in entries:
        assert not SERVER_WORDS.search(_readable(e)), (e.id, SERVER_WORDS.search(_readable(e)).group(0))
        assert not sk.server_only(e), e.id
    assert [q["id"] for q in sk.help_questions()] == [e.id for e in entries]          # the "what can I ask" menu
    for q in sk.help_questions():
        assert not SERVER_WORDS.search(q["question"]), q


def test_no_question_reaches_a_server_answer_in_the_store_build(store):
    """Every question and trigger phrase of the whole corpus is asked: the answer is a Store answer or none (Sidekick abstains)."""
    store_ids = set(sk.STORE_ANSWERS)
    for e in sk.STACK_KNOWLEDGE:
        for text in (e.question, *e.keywords):
            got = sk.answer_stack_question(text)
            assert got is None or (got.id in store_ids and got is sk.STORE_ANSWERS[got.id]), (text, got and got.id)
    for text in ("Vault is sealed. What happened?", "Can I use my own OAuth app?", "How does the Context Runtime work?",
                 "What is the agent-harness?"):
        assert sk.answer_stack_question(text) is None, text
    # a question about keys or data in general gets the Store answer about them, never the server's procedures
    assert sk.answer_stack_question("How do I rotate a secret?") is sk.STORE_ANSWERS["credentials"]
    assert sk.answer_stack_question("If I self-host, what leaves my machine?") is sk.STORE_ANSWERS["data-locality"]


def test_the_store_keys_answer_says_how_the_store_app_keeps_them(store):
    """Pinned: what the Store build does (agentic_os/desktop_credentials.py, deploy/launcher/src-tauri/src/credentials_key.rs)."""
    for q in ("How are my keys kept?", "How are my credentials handled?", "where do my api keys go?", "how is my API key stored"):
        got = sk.answer_stack_question(q)
        assert got is not None and got.id == "credentials", q
        assert got.answer == sk.STORE_ANSWERS["credentials"].answer
    a = sk.STORE_ANSWERS["credentials"].answer
    for words in ("You paste each key into the app yourself", "Where your words may go", "Apps, Connect & verify",
                  "encrypted file (AES-256-GCM)", "sandboxed folder on this Mac", "Keychain", "created on its first start",
                  "never shown back", "written to a log"):
        assert words in a, words
    assert "never pasted" not in a and "consent" not in a.lower()
    assert sk.answer_stack_question("Does the AI see my keys?").id == "secrets-to-model"
    assert sk.answer_stack_question("how do I disconnect an app").id == "revoke"
    assert "its saved key is deleted" in sk.STORE_ANSWERS["revoke"].answer


def test_the_store_data_answers_agree_with_the_privacy_notice_and_the_app_privacy_answer(store):
    """redevops.app/privacy, section 'rAIls Apps (desktop application)': no personal data collected, no telemetry, analytics or crash
    reporting; external services only when the person configures them, data sent directly to the selected provider under its own
    policy; settings and credentials stored locally. App Store Connect App Privacy: Data Not Collected."""
    where = sk.STORE_ANSWERS["data-locality"].answer
    for words in ("stored on this Mac", "Nothing goes to ReDevOps", "only when you set it up", "goes directly from this Mac to that provider",
                  "that provider's own privacy policy applies"):
        assert words in where, words
    share = sk.STORE_ANSWERS["third-party-sharing"].answer
    for words in ("ReDevOps receives nothing from this app", "no telemetry, analytics or crash reporting", "does not pass through ReDevOps servers",
                  "under that provider's own privacy policy"):
        assert words in share, words
    for q in ("does redevops see my data?", "do you sell my data", "is there telemetry?"):
        assert sk.answer_stack_question(q) is sk.STORE_ANSWERS["third-party-sharing"], q
    for q in ("what leaves my mac?", "where is my data kept?"):
        assert sk.answer_stack_question(q) is sk.STORE_ANSWERS["data-locality"], q


def test_the_model_can_choose_only_a_store_answer_in_the_store_build(store):
    class Model:
        def __init__(self, ids):
            self.reply, self.user = json.dumps({"topics": ids}), ""

        def complete(self, system, user):
            self.user = user
            return self.reply

    m = Model(["vault-sealed"])
    assert GroundedSidekick(model=m).answer("the safe thing is locked, what now?") is None     # not offered here, so not usable
    assert not SERVER_WORDS.search(m.user.split("User question:")[0]), "the entries shown to the model are the Store ones"
    assert "[vault-sealed]" not in m.user and "[credentials]" in m.user
    got = GroundedSidekick(model=Model(["credentials"])).answer("in plain terms, where do my keys live?")
    assert got is not None and got.text == sk.STORE_ANSWERS["credentials"].answer
    assert "[vault-sealed]" not in build_user_prompt("anything")


def test_the_default_build_is_unchanged(default):
    assert sk.knowledge() is sk.STACK_KNOWLEDGE
    assert len(sk.help_questions()) == len(sk.STACK_KNOWLEDGE)
    assert sk.answer_stack_question("How are my credentials handled?") is next(e for e in sk.STACK_KNOWLEDGE if e.id == "credentials")
    assert sk.answer_stack_question("Vault is sealed. What happened?").id == "vault-sealed"
    assert "[vault-sealed]" in build_user_prompt("anything")
    for e in sk.STORE_ANSWERS.values():
        assert e not in sk.STACK_KNOWLEDGE                     # the Store texts never replace the default build's entries


def test_a_session_variable_cannot_select_the_store_answers_through_another_build_s_launcher():
    """The marker is STORE_ONLY in the launcher (tests/test_sidecar_env_names.py): only the Store sidecar, which sets it itself, has it."""
    from pathlib import Path
    names = (Path(__file__).resolve().parent.parent / "deploy" / "launcher" / "src-tauri" / "src" / "runtime_env_names.txt").read_text()
    assert "AGENTIC_OS_DISTRIBUTION" not in names.split()
