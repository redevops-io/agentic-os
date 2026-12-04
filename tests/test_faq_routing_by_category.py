"""Every curated answer is given to the questions it is for, and to no question that only shares a word with it.

For each category of stack_knowledge (credentials, tokens, what the model sees, licensing, retention, governance, where data runs, access and scope,
platform secrets, data handling, compliance, getting started, how it works, proactive intelligence): at least three questions that MUST still get that
category's answer and at least three near misses that MUST abstain. A near miss uses the very word the answer is keyed on ("secret" in "secret santa",
"how long" in "how long is the drive", "free" in "is the coffee free", "safe" in "is it safe to walk home") for something else. The matcher is
deterministic, so a question about something this software has (a companion word) is answered and one that only shares the word is not.
Everything goes through the real Sidekick route of the packaged profile; the entry-level check runs the matcher itself.
"""
from __future__ import annotations

import pytest

from agentic_os import stack_knowledge as sk
from tests._desktop_world import DesktopWorld

ABSTAIN = "I do not have an answer to that here"

# category -> (entry ids that may answer, questions that must be answered by one of them, near misses that must abstain)
CATEGORIES = {
    'credentials': (
        ('credentials',),
        [
            'How are my credentials handled?',
            'Where do my passwords go when I connect an app?',
            'Are my tokens kept safe by the stack?',
            'How are secrets handled in this app?',
            'Is my password stored anywhere?',
        ],
        [
            'Where is the secret santa list?',
            "What is the secret sauce in grandma's recipe?",
            'Can you change my wifi password reminder for the gym?',
            'My secret admirer sent flowers',
            'How many tokens does the arcade machine take?',
            'Is the secret garden open on Sundays?',
        ]),
    'tokens': (
        ('credentials', 'secrets-to-model'),
        [
            'Where are my access tokens stored?',
            'Do you keep my OAuth token after I connect?',
            'How are refresh tokens protected?',
            'Can an app leak my token?',
        ],
        [
            'How many tokens does the model use per word?',
            'Where can I buy bus tokens?',
            'What is the token budget of this prompt?',
            'Is a poker token the same as a chip?',
            'My tokens for the arcade are in a jar',
        ]),
    'secrets-to-model': (
        ('credentials', 'secrets-to-model'),
        [
            'Does the AI model ever see my secrets or tokens?',
            'Is my API key sent to the model?',
            'Could the LLM see my password?',
            'Does the AI see my credentials in the prompt?',
        ],
        [
            'Does the model train spend more on weekends?',
            'Does the AI movie have a sequel?',
            'Do the stars leak light?',
            'Can the faucet leak into the model kit?',
            'Does the model agency pay well?',
        ]),
    'licensing': (
        ('licensing',),
        [
            'what is the licence',
            'Is this open source?',
            'How much does it cost?',
            'Is there a free trial?',
            'Do I have to pay for it?',
            'Can I use it commercially?',
            'What are the licensing terms?',
        ],
        [
            'Is the coffee free?',
            'What is the price of a flight to Paris?',
            'Does the museum have a free day?',
            'How much is the rent on the flat?',
            'Is the pool free of algae?',
            'How much wood can a woodchuck chuck?',
            'What does a haircut cost?',
        ]),
    'retention': (
        ('retention',),
        [
            'How long do you keep my data?',
            'Do you retain my files?',
            'How long are my conversations kept?',
            'Can I delete my data?',
            'What is your data retention policy?',
        ],
        [
            'How long is the drive to the airport?',
            'How long does it take to boil an egg?',
            'How long should I steep the tea?',
            'Do restaurants retain their chefs?',
            'How do I purge the parking lot of snow?',
            'What is the retention of the old building?',
        ]),
    'governance': (
        ('governance', 'proactive-governance-learning', 'approvals-stay-pending'),
        [
            'Can the AI do something dangerous without asking?',
            'Does it run actions automatically without approval?',
            'Is it safe to let the AI act on my files?',
            'Will the agent act on its own?',
        ],
        [
            'Is it safe to walk home at night?',
            'Does the thermostat adjust automatically?',
            'Is the neighbourhood dangerous?',
            'Which gate does my flight leave from?',
            'Is the cat safe in the garden?',
            'Does the sprinkler turn on automatically?',
        ]),
    'data location': (
        ('data-locality', 'model-locality', 'self-host', 'offline-local-apps'),
        [
            'Is my data processed locally or in the cloud?',
            'Where does the AI run?',
            'If I self-host, what actually leaves my machine?',
            'Does it work offline?',
            'Is it possible to run it air-gapped?',
        ],
        [
            'Is the shop offline?',
            'Where does the river run?',
            'Is my phone offline?',
            'Where does the marathon run?',
            'Which cloud is in the forecast tomorrow?',
            'Does the bus run on Sunday?',
        ]),
    'access and scope': (
        ('revoke', 'connect-scope', 'offline-local-apps', 'add-connector'),
        [
            "How do I revoke an app's access?",
            'Can I disconnect Google from my account?',
            'What scope does the Google connection get?',
            'Can I add a custom connector?',
            'Which apps work without internet?',
        ],
        [
            'How do I disconnect the washing machine hose?',
            'Please unlink the two chains on my bike',
            'What is the scope of the building project?',
            'Can I revoke my driving permit?',
            "Which apps are on my phone's home screen?",
            'My mailbox is full of leaves',
        ]),
    'platform secrets': (
        ('production-secrets', 'vault-sealed', 'secrets-where', 'secrets-fetch', 'secrets-override', 'secrets-rotate', 'approvals-stay-pending', 'outreach-real-send-gate'),
        [
            'How are production secrets kept?',
            'The vault is sealed, what do I do?',
            'Where are my secrets?',
            'How do I rotate a secret?',
            'Why do approved actions stay pending?',
        ],
        [
            'Is the bank vault open on Saturday?',
            'Is the vault of the cathedral worth visiting?',
            'How do I encrypt the cake with frosting?',
            'Where do the pole vault events start?',
            'Is the file cabinet encrypted in the story?',
            'My coffee is still pending in the queue',
        ]),
    'data handling': (
        ('third-party-sharing', 'self-host', 'data-locality'),
        [
            'Do you share my data with third parties?',
            'Will you sell my data?',
            'Is my data used for training?',
            'Will you train on my data?',
        ],
        [
            'Will you share the pizza with me?',
            'Do third parties like the new rules at school?',
            'Can I train for a marathon?',
            'Is the train to the airport on time?',
            'I want to send a postcard to a friend',
        ]),
    'compliance': (
        ('compliance',),
        [
            'Is it GDPR compliant?',
            'Do you have SOC 2 certification?',
            'Is the stack HIPAA compliant?',
            'Can I meet my compliance obligations with it?',
        ],
        [
            'Is the plumber certified?',
            'Which regulator oversees the football league?',
            'What is the certification of my diving course?',
            'Is the milk certified organic?',
            'Is the architecture of that church gothic?',
        ]),
    'getting started': (
        ('pick-apps', 'mission-vs-workflow', 'support-contact'),
        [
            'Can I pick which apps to install?',
            'What is a mission?',
            'What is the difference between a mission and a workflow?',
            'How do I contact the team?',
            'Where can I get help from you?',
        ],
        [
            'Can I pick a card from the deck?',
            'What is the mission of the museum?',
            'Can you help me with my homework?',
            'Install all the windows updates please',
            'Which workflow suits my kitchen renovation?',
        ]),
    'how it works': (
        ('arch-overview', 'context-runtime', 'redevops-rag', 'mission-runtime', 'discovery-runtime', 'execution-planner', 'agent-harness', 'governance-plane', 'projects-sidekick-arch'),
        [
            'How does the stack work?',
            'How does retrieval work?',
            'How does the mission runtime work?',
            'What is the agent harness?',
            'How does the execution planner design the work?',
        ],
        [
            'How does a washing machine work?',
            'How does the stock market work?',
            'What is the architecture of the Louvre?',
            'Where is the sandbox in the playground?',
            'What is the trajectory of the rocket?',
            'What is a prep chef paid?',
        ]),
    'proactive': (
        ('proactive-overview', 'priority-engine', 'opportunity-vs-intervention', 'crm-next-best-action', 'support-resolution-intelligence', 'projects-execution-risk-radar', 'growth-trend-intelligence', 'creator-intelligence', 'outreach-intent-radar', 'recruiting-fit-engine', 'research-info-gain-planner', 'knowledge-debt-radar', 'knowledge-frontier', 'analytics-anomaly-action', 'wealth-assumption-drift', 'proactive-governance-learning'),
        [
            'What is the priority engine?',
            'How does the next best action work for deals?',
            'What is the execution risk radar?',
            'How does the knowledge frontier decide what to learn next?',
            'Why did the metric change, can it explain?',
        ],
        [
            'What is the priority of this parking space?',
            'Is there an anomaly in the sky tonight?',
            'A contradiction in terms is a figure of speech',
            'What is the radar speed limit on this road?',
            'What is a good next move in chess?',
            'Which concept art is rising?',
        ]),
}
POSITIVE = [(c, q, ids) for c, (ids, pos, _neg) in CATEGORIES.items() for q in pos]
NEAR_MISS = [(c, q) for c, (_ids, _pos, neg) in CATEGORIES.items() for q in neg]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    from _pytest.monkeypatch import MonkeyPatch
    mp = MonkeyPatch()
    w = DesktopWorld(tmp_path_factory.mktemp("faq-routing"), mp, apps=True)
    yield w
    mp.undo()


def ask(w, text):
    r = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": text})
    assert r.status_code == 200, r.text
    return r.json()


def test_every_category_has_three_questions_and_three_near_misses():
    assert len(CATEGORIES) >= 14
    for c, (ids, pos, neg) in CATEGORIES.items():
        assert len(pos) >= 3 and len(neg) >= 3, c
        assert all(i in {e.id for e in sk.STACK_KNOWLEDGE} for i in ids), c
    assert {e.topic for e in sk.STACK_KNOWLEDGE} == {"Credentials", "Data handling", "Access & scope", "Governance", "Cost & licensing", "Getting started",
                                                    "How it works", "Proactive intelligence (roadmap)", "Platform secrets"}


@pytest.mark.parametrize("category,q,ids", POSITIVE)
def test_a_question_a_category_is_for_still_gets_an_answer_of_that_category(category, q, ids):
    got = sk.answer_stack_question(q)
    assert got is not None and got.id in ids, (category, q, got and got.id)


@pytest.mark.parametrize("category,q,ids", POSITIVE)
def test_and_so_does_the_real_sidekick(world, category, q, ids):
    r = ask(world, q)
    topics = {e.topic for e in sk.STACK_KNOWLEDGE if e.id in ids}
    assert not r["text"].startswith(ABSTAIN) and r.get("topic") in topics | {"Priorities"}, (category, q, r.get("topic"))


@pytest.mark.parametrize("category,q", NEAR_MISS)
def test_a_near_miss_abstains_matcher(category, q):
    assert sk.answer_stack_question(q) is None, (category, q, sk.answer_stack_question(q).id)


@pytest.mark.parametrize("category,q", NEAR_MISS)
def test_a_near_miss_abstains_in_the_real_sidekick(world, category, q):
    r = ask(world, q)
    assert r["text"].startswith(ABSTAIN) and r.get("topic") == "Sidekick", (category, q, r.get("topic"), r["text"][:80])


def test_the_secret_santa_question_abstains():
    assert ask_once("Where is the secret santa list?").startswith(ABSTAIN)


def ask_once(q):
    from _pytest.monkeypatch import MonkeyPatch
    import tempfile, pathlib
    mp = MonkeyPatch()
    try:
        w = DesktopWorld(pathlib.Path(tempfile.mkdtemp()), mp, apps=True)
        return ask(w, q)["text"]
    finally:
        mp.undo()


def test_every_entry_still_answers_its_own_question_as_it_did_before_the_matcher_changed():
    sibling = {"secrets-to-model": "credentials", "self-host": "data-locality", "offline-local-apps": "self-host", "add-connector": None, "secrets-where": "credentials"}
    for e in sk.STACK_KNOWLEDGE:
        got = sk.answer_stack_question(e.question)
        assert (got.id if got else None) == sibling.get(e.id, e.id), e.question
