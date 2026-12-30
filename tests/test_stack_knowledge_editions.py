"""Sidekick's curated answers are ONE set in every build: the Mac App Store version and the desktop download give the same answers.

Owner rule (docs/EDITIONS.md): only deployment mechanics may differ between the editions. The Store build used to offer 5 answers and the desktop
download about 51; an entry that describes how something is installed or run now says how each edition does it instead of being dropped.

The App Store review constraint still holds: the part of an answer about THIS app (``KnowledgeEntry.here``) never uses a word of the server product,
so no answer claims a feature this app does not have; what is true of a server installation or of the stack as a whole is served only after a lead
that says so (``SERVER``, ``STACK``)."""
from __future__ import annotations

import json
import re

import pytest

from agentic_os import stack_knowledge as sk
from agentic_os.sidekick_assistant import GroundedSidekick, build_user_prompt

#: the server product's words, listed here on their own (not taken from the module), so the module's rule is tested, not trusted
SERVER_WORDS = re.compile(r"deployment|deployed|credential ?broker|connect layer|consent screen|consent flow|\boperator|\bvault\b|kubernetes|"
                          r"kubectl|\bhelm\b|cluster|self-?host|tenant|your infrastructure|oauth|redevops-connectors|"
                          r"not shipped|on the roadmap|planned", re.I)
BY_ID = {e.id: e for e in sk.STACK_KNOWLEDGE}


def _served(monkeypatch, flavour):
    if flavour:
        monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", flavour)
    else:
        monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)
    return sk.knowledge(), sk.help_questions(), build_user_prompt("anything")


#: what a person of a Store app must never read in Sidekick (Store build 4 UI audit B4-01): server operations, internal commands, the
#: owner's own infrastructure, the other edition's downloads and platforms, and what the stack plans or validated only in simulation
NOT_FOR_THE_STORE = re.compile(r"vault kv|agentic-os secrets|security find-generic|docker compose|kubectl|powershell|vibexgen|secrets\.env|"
                               r"download|windows|linux|not shipped|in simulation|roadmap", re.IGNORECASE)


def test_the_store_build_serves_the_part_about_this_app_and_the_desktop_download_the_whole_set(monkeypatch):
    store, menu, prompt = _served(monkeypatch, "mas")
    desktop = _served(monkeypatch, "")
    assert desktop[0] is sk.STACK_KNOWLEDGE and len(desktop[0]) >= 50
    assert store is sk.STORE_KNOWLEDGE
    assert [e.id for e in store] == [e.id for e in sk.STACK_KNOWLEDGE if e.here and e.id not in sk.STORE_LEAVES_OUT]
    for e in store:
        assert e.answer == sk.STORE_TEXT.get(e.id, BY_ID[e.id].here) and not e.server, e.id
        for text in (e.answer, e.detail):
            assert not any(lead in text for lead in sk.LEADS), e.id
            assert not sk.SERVER_ONLY_TERMS.search(text) and not SERVER_WORDS.search(text), e.id
            assert not NOT_FOR_THE_STORE.search(text), (e.id, NOT_FOR_THE_STORE.search(text).group(0))
    assert {q["id"] for q in menu} <= {e.id for e in store} and "install-editions" not in {q["id"] for q in menu}
    assert not any(lead in prompt for lead in sk.LEADS) and not NOT_FOR_THE_STORE.search(prompt)


def test_the_owners_internal_vault_mount_is_named_in_no_answer_of_any_edition():
    for e in sk.STACK_KNOWLEDGE:
        assert "vibexgen" not in f"{e.answer} {e.detail}", e.id


def test_a_question_gets_in_the_store_build_the_part_about_this_app_of_the_same_entry(monkeypatch):
    questions = [t for e in sk.STACK_KNOWLEDGE for t in (e.question, *e.keywords)]
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    store = [sk.answer_stack_question(q) for q in questions]
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION")
    served = {e.id for e in sk.STORE_KNOWLEDGE}
    for q, got in zip(questions, store):
        whole = sk.answer_stack_question(q)
        if whole is not None and whole.id in served:                   # the Store set keeps the order: the same entry wins
            assert got is not None and got.id == whole.id and got.answer == sk.STORE_TEXT.get(whole.id, whole.here), q
        assert got is None or got.id in served, q


def test_no_part_about_this_app_uses_a_word_of_the_server_product():
    for e in sk.STACK_KNOWLEDGE:
        assert not SERVER_WORDS.search(e.here), (e.id, SERVER_WORDS.search(e.here).group(0))
        assert not sk.SERVER_ONLY_TERMS.search(e.here), e.id


def test_what_is_true_elsewhere_is_served_only_after_a_lead_that_says_where():
    for e in sk.STACK_KNOWLEDGE:
        if e.server:
            assert e.lead in sk.LEADS
            assert e.answer == " ".join(p for p in (e.here, e.lead, e.server) if p), e.id
            assert e.answer.index(e.lead) == (len(e.here) + 1 if e.here else 0), e.id
        else:
            assert e.answer == e.here and e.here, e.id
        # a server word in the served text is never before the lead
        m = sk.SERVER_ONLY_TERMS.search(e.answer)
        assert m is None or (e.server and m.start() > e.answer.index(e.lead)), (e.id, m and m.group(0))


def test_an_entry_about_the_roadmap_or_the_architecture_is_led_as_about_the_stack():
    for e in sk.STACK_KNOWLEDGE:
        if "roadmap" in e.topic.lower() or e.topic == "How it works":
            assert e.lead == sk.STACK and e.answer.startswith(sk.STACK) and not e.here, e.id
        if e.topic == "Platform secrets":
            assert e.lead == sk.SERVER and e.here, e.id          # each says what this app does instead


def test_the_menu_offers_no_question_about_the_server_product_and_every_other_entry():
    ids = [q["id"] for q in sk.help_questions()]
    for e in sk.STACK_KNOWLEDGE:
        assert (e.id in ids) is (not sk.SERVER_ONLY_TERMS.search(e.question)), e.id
    assert {"vault-sealed", "self-host", "byo-oauth"}.isdisjoint(ids)
    assert {"set-up-model", "connect-app", "connect-agent", "install-editions", "sidekick-help"} <= set(ids)


@pytest.mark.parametrize("q,eid", [
    ("How do I connect a model?", "set-up-model"), ("How do I set up a model?", "set-up-model"),
    ("how do I connect the apps to the LLM endpoint?", "set-up-model"), ("how do I set up an openai compatible endpoint", "set-up-model"),
    ("can I use LM Studio?", "set-up-model"), ("How do I connect my CRM?", "connect-app"), ("how do I connect the apps to the control plane?", "connect-app"),
    ("why are the dashboards not available?", "connect-app"), ("How do I connect Claude Desktop?", "connect-agent"), ("can I use claude code with it", "connect-agent"),
    ("How do I deploy this on Kubernetes?", "install-editions"), ("how do I start the community suite?", "install-editions"),
    ("what is the difference between the Mac App Store version and the desktop download?", "install-editions"), ("what can I ask?", "sidekick-help"),
])
def test_the_owners_setup_questions_have_their_own_answers(q, eid):
    """The TestFlight audit (TF-4): without a model these got "I do not have an answer to that here"; with one, an unrelated entry."""
    got = sk.answer_stack_question(q)
    assert got is not None and got.id == eid, (q, got and got.id)


def test_the_setup_answers_name_the_screens_a_person_uses():
    for eid, words in {
        "set-up-model": ("Settings, then Models", "Look for a model server on this computer", "Use this model", "Authorize",
                         "OpenAI-compatible", "http://127.0.0.1:PORT", "/v1", "Test", "Selected"),
        "connect-app": ("Connections, then Apps, then Available", "Twenty CRM", "ERPNext", "Connect & verify", "http://localhost:PORT", "Connect only"),
        "connect-agent": ("Connections, then Agents", "Claude Desktop", "Approvals", "no agent can approve", "Revoke"),
        "install-editions": ("Mac App Store version", "desktop download", "Docker", "Terminal", "Connections, Apps", "Folders"),
    }.items():
        for w in words:
            assert w in BY_ID[eid].answer, (eid, w)


def test_the_keys_answer_says_how_this_app_keeps_them_in_either_edition():
    """Pinned: agentic_os/desktop_credentials.py and the launcher's key record (every desktop build keeps its master key in the system key store)."""
    for q in ("How are my keys kept?", "How are my credentials handled?", "where do my api keys go?", "how is my API key stored"):
        got = sk.answer_stack_question(q)
        assert got is not None and got.id == "credentials", q
    a = BY_ID["credentials"].here
    for words in ("You enter each key yourself", "Where your words may go", "Connect & verify", "encrypted file (AES-256-GCM)",
                  "the sandboxed folder macOS gives the app", "Keychain", "Credential Manager", "Secret Service", "created on its first start",
                  "never shown back", "written to a log"):
        assert words in a, words
    assert "never pasted" not in a and "consent" not in a.lower()
    assert sk.answer_stack_question("Does the AI see my keys?").id == "secrets-to-model"
    assert sk.answer_stack_question("how do I disconnect an app").id == "revoke"
    assert "its saved key is deleted" in BY_ID["revoke"].here


def test_the_data_answers_agree_with_the_privacy_notice_and_the_app_privacy_answer():
    """redevops.app/privacy, section 'rAIls Apps (desktop application)': no personal data collected, no telemetry, analytics or crash
    reporting; external services only when the person configures them, data sent directly to the selected provider under its own
    policy; settings and credentials stored locally. App Store Connect App Privacy: Data Not Collected."""
    where = BY_ID["data-locality"].here
    for words in ("stored on this computer", "Nothing goes to ReDevOps", "only when you set it up", "goes directly from this computer to that provider",
                  "that provider's own privacy policy applies"):
        assert words in where, words
    share = BY_ID["third-party-sharing"].here
    for words in ("ReDevOps receives nothing from this app", "no telemetry, analytics or crash reporting", "does not pass through ReDevOps servers",
                  "under that provider's own privacy policy"):
        assert words in share, words
    for q in ("does redevops see my data?", "do you sell my data", "is there telemetry?"):
        assert sk.answer_stack_question(q).id == "third-party-sharing", q
    for q in ("what leaves my mac?", "where is my data kept?"):
        assert sk.answer_stack_question(q).id == "data-locality", q
    # what may reach a model: the kinds the screens offer (records and figures from applications are not sent by anything yet: TF-9)
    assert "records and figures" not in BY_ID["secrets-to-model"].here


@pytest.mark.parametrize("q,eid", [
    ("where are my secrets stored?", "secrets-where"), ("how do I fetch and decode a secret", "secrets-fetch"),
    ("how can I set my own secret value", "secrets-override"), ("how do I rotate a secret", "secrets-rotate"),
    ("why do approved actions stay pending?", "approvals-stay-pending"), ("what do I need for the outreach real send gate", "outreach-real-send-gate"),
    ("Vault is sealed. What happened?", "vault-sealed"),
])
def test_server_procedures_are_answered_in_both_editions_after_what_this_app_does(q, eid):
    got = sk.answer_stack_question(q)
    assert got is not None and got.id == eid
    assert got.here and got.answer.startswith(got.here) and sk.SERVER in got.answer
    if eid != "vault-sealed":
        assert "SECRETS.md" in got.source


def test_an_entry_for_a_screen_this_version_does_not_have_is_not_served():
    pending = {e.id for e in sk.PENDING}
    assert "run-template" in pending and pending.isdisjoint(BY_ID)
    assert sk.answer_stack_question("how do I run a workflow template?") is None or sk.answer_stack_question("how do I run a workflow template?").id not in pending


def test_the_model_chooses_among_the_entries_of_its_edition(monkeypatch):
    class Model:
        def __init__(self, ids):
            self.reply, self.user = json.dumps({"topics": ids}), ""

        def complete(self, system, user):
            self.user = user
            return self.reply

    for flavour in ("mas", ""):
        if flavour:
            monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", flavour)
        else:
            monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)
        m = Model(["vault-sealed"])
        got = GroundedSidekick(model=m, context_window=65536, help_tokens=65536).answer("the safe thing is locked, what now?")   # every entry fits
        assert got is not None and got.text.startswith("This app has no separate secret store")
        assert got.text == (BY_ID["vault-sealed"].here if flavour else BY_ID["vault-sealed"].answer)      # the Store build: the part about this app
        assert "[set-up-model]" in m.user and "[credentials]" in m.user
        assert ("[arch-overview]" in m.user) is (not flavour)            # an entry only about the stack is not offered in the Store build


def test_a_session_variable_cannot_select_the_store_build_through_another_build_s_launcher():
    """The marker is STORE_ONLY in the launcher (tests/test_sidecar_env_names.py): only the Store sidecar, which sets it itself, has it."""
    from pathlib import Path
    names = (Path(__file__).resolve().parent.parent / "deploy" / "launcher" / "src-tauri" / "src" / "runtime_env_names.txt").read_text()
    assert "AGENTIC_OS_DISTRIBUTION" not in names.split()
