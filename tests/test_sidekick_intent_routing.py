"""Which question gets which answer. A question about the person's own business (payments, approvers, refunds, limits) is not a question about
the software's licence, secrets or data handling, and a word the question shares with one of those answers is not a reason to give it.

Found by an independent retest of the desktop 0.1.8 prerelease: "Any failed payments?" and "We want two approvers on big payments, can you do that?"
were answered with the licensing explanation, because the licence's trigger ``pay`` matched inside "payments". The cause was the matcher, which took
a short word anywhere in a question, even inside another word, and a generic word ("how much", "cost", "free", "automatically") however the
question was about something else. Where the app has no authoritative answer, Sidekick says so.

Everything here goes through the real app (the local gate, the live provider the packaged app runs, the real Sidekick route).
"""
from __future__ import annotations

import pytest

from agentic_os import stack_knowledge as sk
from tests._desktop_world import DesktopWorld

ABSTAIN = "I do not have an answer to that here"

LICENCE = [
    "what is the licence", "What licence is this under?", "How is it licensed?", "Is this open source?", "is it open-source?", "Is it free?",
    "How much does it cost?", "How much would the hosted version cost?", "Do I have to pay for it?", "What do I pay for?", "What does pricing look like?",
    "Is there a free trial?", "Can I use it commercially?", "Can I resell this?", "What is the AGPL?", "Do you have a subscription?",
    "What are the licensing terms?", "Is the licence AGPL or something else?", "What does the Commons Clause mean for me?", "Can my company use it for free?",
]
BUSINESS = [
    "Any failed payments?", "We want two approvers on big payments, can you do that?", "Who is paying us late?", "How much did we refund last month?",
    "What is the refund limit for support agents?", "Who can approve a refund?", "Who can approve payments over 10000?", "Can I set a spending limit per approver?",
    "Which invoices are overdue?", "How much does a failed payment cost us?", "Is the payment gateway free of errors?", "Which customers have not paid?",
    "What is our current balance?", "Show me the latest transactions", "Do refunds happen automatically?", "How long do approvals stay open?",
    "How long until my approval expires?", "Are payments stored anywhere?", "What is the limit on a single transfer?", "Can an agent approve its own request?",
    "Who approved the last payment?", "Can I require two people to sign off a purchase order?", "What is the price of our enterprise plan?",
    "How much will my customers pay?", "Set up a free tier for my users", "We need a trial period for new customers", "What is the token limit for the model?",
    "Is the free shipping threshold configurable?", "Do we offer refunds on subscriptions?", "What does it cost to run a refund?",
    "how much am I allowed to approve", "How many approvers does it take to release a payment?", "Can big payments need a second approver?",
    "What are the approval limits?", "Escalate payments over $5k to the CFO", "Why was my payment rejected?", "Can you repair the broken payment link?",
]
UNRELATED = ["Hello", "thanks!", "tell me a joke", "What is the weather in Paris", "how are you", "who are you", "What is the capital of France?",
             "Can you write me a poem?", "what time is it", "good morning"]
GARBLED = ["asdf qwer zxcv", "", "   ", "???", "!!!!!!!!", "$%^&*()", "a" * 3000]
STILL_ANSWERED = {
    "How are my credentials handled?": "Credentials", "Does the AI model ever see my secrets or tokens?": "Credentials",
    "If I self-host, what actually leaves my machine?": "Data handling", "Is it compliant with GDPR?": "Governance",
    "Can I revoke access to my account?": "Access & scope", "Where does the AI run?": "Data handling",
}


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    from _pytest.monkeypatch import MonkeyPatch
    mp = MonkeyPatch()
    w = DesktopWorld(tmp_path_factory.mktemp("routing"), mp, apps=True)
    yield w
    mp.undo()


def ask(w, text):
    r = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": text})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("q", LICENCE)
def test_a_licence_question_gets_the_licence_answer(world, q):
    r = ask(world, q)
    assert r.get("topic") == "Cost & licensing" and "source-available" in r["text"], (q, r)


@pytest.mark.parametrize("q", BUSINESS)
def test_a_question_about_the_persons_own_business_is_not_answered_from_the_licence_or_the_stack_notes(world, q):
    r = ask(world, q)
    assert r["text"].startswith(ABSTAIN) and r.get("topic") == "Sidekick", (q, r)
    assert "licence" not in r["text"].lower() and "AGPL" not in r["text"]


@pytest.mark.parametrize("q", UNRELATED + GARBLED)
def test_chit_chat_and_garbled_input_abstain_explicitly(world, q):
    r = ask(world, q)
    assert r["text"].startswith(ABSTAIN), (q[:40], r)


@pytest.mark.parametrize("q,topic", sorted(STILL_ANSWERED.items()))
def test_the_other_curated_answers_still_answer_what_they_are_for(world, q, topic):
    r = ask(world, q)
    assert r.get("topic") == topic, (q, r)


@pytest.mark.parametrize("q", ["Which approvals are pending?", "are there approvals waiting for me", "anything awaiting my approval?"])
def test_a_question_about_what_waits_is_answered_from_what_waits_not_from_notes(world, q):
    r = ask(world, q)
    assert r["topic"] == "Priorities" and r["text"].startswith("Nothing needs you right now"), (q, r)


def test_every_curated_question_is_routed_exactly_as_it_was_before_the_matcher_changed():
    # the canonical question of each entry; four are not routed to their own entry (a sibling shares their words); secrets-to-model is, since its words name keys and the model
    sibling = {"self-host": "data-locality", "offline-local-apps": "self-host", "add-connector": None, "secrets-where": "credentials"}
    for e in sk.STACK_KNOWLEDGE:
        got = sk.answer_stack_question(e.question)
        assert (got.id if got else None) == sibling.get(e.id, e.id), e.question


def test_a_short_word_is_a_word_and_a_business_word_withdraws_the_generic_terms():
    assert sk.answer_stack_question("any failed payments?") is None and sk.answer_stack_question("can you repair this") is None
    assert sk.answer_stack_question("do I pay for this") is not None and sk.answer_stack_question("what does it cost") is not None
    assert sk.answer_stack_question("is the licence ok for refunds") is not None            # a specific term still counts beside a business word


def test_there_are_at_least_sixty_cases_here():
    assert len(LICENCE) + len(BUSINESS) + len(UNRELATED) + len(GARBLED) + len(STILL_ANSWERED) >= 60
