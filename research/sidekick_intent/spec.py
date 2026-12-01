"""The declarative side of the intent+slot classifier.

A FAQ entry stays what it is (``agentic_os.stack_knowledge.KnowledgeEntry``: the curated, authoritative answer). What this module adds, per entry, is WHAT A
QUESTION MUST BE ABOUT for the entry to be allowed to answer it:

* ``cues``      -- regular expressions over the folded, typo-corrected clause. ``strong`` ones are specific enough to carry an intent alone ("licence", a
                   conjunction of "ai" + "see" + "password"); the others are ordinary words ("cost", "free", "token") that count only beside a subject. The
                   group ``(?P<h>...)`` marks the head of the cue: the words around it are what the classifier reads as context.
* ``examples``  -- questions that MUST be answered by the entry; ``counter_examples`` -- questions that share its words and MUST NOT be.
                   ``validate()`` checks both for every declared entry, so a new entry cannot be added without saying what it is not.

Entries not declared here are converted mechanically from their ``keywords`` (strong, unless the product's own matcher already treats the word as ordinary,
``stack_knowledge._NEEDS``), so the whole existing FAQ is covered from the first run; ``EXTRA`` adds the cues a paraphrase needs.
Standard library only; the product module is read, never changed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

CRED = r"(?:credentials?|passwords?|passcodes?|tokens?|secrets?|api[- ]?keys?|keys|logins?|oauth)"
AIW = r"(?:ai|llm|model|agents?|assistant|bot|sidekick|copilot)"
ASK = r"(?:where|how|who|what|does|do|is|are|can|could|will|would|safe|protected|stored?|kept|saved|visible)"


@dataclass(frozen=True)
class Cue:
    rx: str
    strong: bool = True
    needs: Tuple[str, ...] = ()          # companion words of a weak cue (a subject or an aspect the entry is about)


@dataclass(frozen=True)
class Declared:
    cues: Tuple[Cue, ...] = ()
    examples: Tuple[str, ...] = ()
    counter_examples: Tuple[str, ...] = ()
    topical: Tuple[str, ...] = ()        # words that are on topic for this entry (its subject): never evidence against it


#: the product's own ``_NEEDS`` knows which trigger words are ordinary; these too are (word -> companion words), found by the validation counter-examples
ORDINARY: Dict[str, Tuple[str, ...]] = {
    "decode": ("secret", "secrets", "value", "base64", "token", "tokens", "password", "stored", "credential", "key", "keys"),
}


def S(*rx: str) -> Tuple[Cue, ...]:
    return tuple(Cue(r, True) for r in rx)


#: declared per entry id: cues beyond the converted keywords, examples, counter-examples (a handful here; the rest of the FAQ is validated by the repo's corpora)
EXTRA: Dict[str, Declared] = {
    "licensing": Declared(
        S(r"(?P<h>(?:paid|premium|enterprise) (?:version|plan|tier|edition))", r"(?P<h>subscriptions?)\b", r"(?P<h>pricing)\b", r"(?P<h>per (?:month|year|seat|user))\b",
          r"\bwithout (?P<h>paying)", r"(?P<h>redistribut\w*)", r"(?P<h>free (?:tier|trial|plan|version|edition))", r"(?P<h>commercial\w*)", r"(?P<h>source[- ]available)",
          r"(?P<h>terms of use)", r"(?P<h>licen[cs]\w*)", r"(?P<h>open[- ]?source)", r"(?:how much|what) (?:does|is|would|will|do) (?:it|this|the (?:app|software|product|stack|platform|hosted version|service)|sidekick|redevops|you) (?P<h>cost|charge)"),
        ("What is the licence?", "Is there a paid version of this?", "Can I use it commercially?"),
        ("What does it cost to repair a car?", "Is the coffee free?", "Is there a free trial of Netflix?", "What does a fishing licence cost?")),
    "credentials": Declared(
        S(rf"(?=.*\b{ASK}\b)(?=.*\b(?:kept|stored?|safe|protected|encrypted|readable|read|handled|saved|end up|secured|logged|written|access)\b)(?P<h>{CRED})\b",
          r"(?P<h>(?:login|log in|sign[- ]?in) (?:details|information|info|credentials))"),
        ("How are my credentials handled?", "Are the passwords I enter encrypted when they are stored?"),
        ("Can you keep a secret?", "How many tokens does the arcade machine take?")),
    "secrets-to-model": Declared(
        S(rf"(?=.*\b{AIW}\b)(?=.*\b(?:see|sees|read|reads|visible|look(?:s)? at|sent|included|include|access|learn|know)\b)(?=.*\b{CRED})(?P<h>{CRED})\b"),
        ("Does the AI model ever see my secrets or tokens?", "Is my API key sent to the model?"),
        ("Does the model agency pay well?", "How many tokens does the model use per word?")),
    "data-locality": Declared(
        S(r"(?=.*\b(?:uploaded?|sent|leave|leaves|leaving|transmitted|processed|synced|stay|stays)\b)(?P<h>servers?|cloud|network|machine|laptop|computer|device|internet|locally)\b",
          r"(?P<h>air[- ]?gapped)", r"(?P<h>no internet)", r"(?P<h>(?:keep|run|stay|stays)\b.{0,25}\b(?:on|in) (?:my|our) (?:own )?(?:laptop|machine|computer|device|premises|network))",
          r"(?P<h>on[- ]prem\w*)"),
        ("Is my data processed locally or in the cloud?", "Can I keep everything on my own laptop?"),
        ("Which cloud is in the forecast tomorrow?", "Is the shop offline?")),
    "retention": Declared(
        S(r"(?=.*\b(?:history|data|chats?|conversations?|files|uploads?|content|messages|memory)\b)(?P<h>wip(?:e|ed)|eras(?:e|ed)|delet(?:e|ed|ion)|forgotten|removed|forget)\b",
          r"\b(?P<h>hold)s? on to\b", r"(?:data|history|chat) (?P<h>deletion|erasure)", r"(?P<h>retention)"),
        ("How long do you keep my data?", "Can my history be wiped completely?"),
        ("How long is the drive to the airport?", "Do restaurants retain their chefs?")),
    "governance": Declared(
        S(rf"(?=.*\b(?:{AIW}|it|you|stack)\b)(?P<h>without (?:asking|approval|permission|my say-so|confirm\w*|a human|human \w+|checking))",
          r"(?P<h>say-so)\b", r"(?P<h>irreversible)\b", r"\b(?P<h>final word)\b", r"(?P<h>human[- ]in[- ]the[- ]loop)", r"(?P<h>risky (?:actions?|steps?))",
          r"(?:blocked|held|parked) until (?:i|you|someone|a human) (?P<h>approve)"),
        ("Can the AI do something dangerous without asking?", "Are risky actions blocked until I approve them?"),
        ("Is it safe to walk home at night?", "Does the thermostat adjust automatically?")),
    "third-party-sharing": Declared(
        S(r"(?P<h>train(?:ed|ing)?) (?:on|your|the|a)\b", r"(?:sell|selling|sold) (?:\w+ ){0,3}(?P<h>data|information|info)", r"(?P<h>other companies)", r"(?P<h>third[- ]part(?:y|ies))"),
        ("Do you share my data with third parties?", "Will you train on my data?"),
        ("Can I train for a marathon?", "Will you share the pizza with me?")),
    "revoke": Declared(
        S(r"(?P<h>cut off)\b.{0,25}\baccess", r"remove (?:a |an |the )?(?:connected )?(?P<h>account|app|connection|integration)\b", r"(?P<h>deauthori[sz]e)"),
        ("How do I revoke an app's access?", "How do I remove a connected account?"),
        ("Can I revoke my driving permit?", "How do I disconnect the washing machine hose?")),
    "support-contact": Declared(
        S(r"(?:talk|speak) to (?P<h>a (?:real |actual )?(?:person|human)|someone|somebody)", r"(?P<h>something breaks)", r"(?:real|actual) (?P<h>person|human)\b"),
        ("How do I contact the team?", "Who do I talk to if something breaks?"),
        ("Can you help me with my homework?",)),
    "mission-vs-workflow": Declared(
        S(r"(?:what is|what's|what exactly is|explain) (?:a |an )?(?P<h>mission)s?\b", r"(?P<h>workflow)s? (?:differ|different|versus|vs)", r"difference between (?:a |an )?(?P<h>mission|workflow)"),
        ("What is a mission?",), ("What is the mission of the museum?", "Which workflow suits my kitchen renovation?")),
    "secrets-fetch": Declared(
        S(r"(?P<h>(?:get|fetch|decode|retrieve|show|read|print)\b.{0,25}\bvalues? of (?:a |the |my )?(?:\w+ )?secrets?)", r"(?P<h>decode)\b.{0,20}\bsecrets?"),
        ("How do I fetch or decode a secret?",), ("How do I decode the message on the cake?",)),
    "secrets-where": Declared(
        S(r"(?P<h>(?:secrets?|credentials?) file)\b", r"(?P<h>where (?:is|are) .{0,20}(?:secrets?|credentials?) (?:kept|stored|saved))"),
        ("Where are my platform secrets stored?",), ("Where is the secret santa list?",)),
    "approvals-stay-pending": Declared(
        S(r"(?P<h>(?:approved|approval) (?:\w+ )?(?:action|request|step)s?.{0,25}(?:pending|staged|stuck|waiting))", r"(?P<h>still pending)"),
        ("Why do approved actions stay pending?",), ("My coffee is still pending in the queue",)),
    "compliance": Declared(
        S(r"(?P<h>iso ?27001)", r"(?P<h>hipaa)\b", r"(?P<h>ccpa)\b", r"(?P<h>obligations)", r"(?P<h>rgpd|dsgvo)\b", r"(?P<h>gdpr)"),
        ("Is it GDPR compliant?", "Are you HIPAA ready?"), ("Is the milk certified organic?", "Is the plumber certified?")),
    "proactive-overview": Declared(
        S(r"(?P<h>worth my attention)", r"what (?:should|do) i (?P<h>work on) next"),
        ("What should I work on next?",), ("What is the priority of this parking space?",)),
    "crm-next-best-action": Declared(
        S(r"(?P<h>next best action)", r"(?P<h>deal radar)", r"which (?P<h>deals) (?:need|to chase|should i)"),
        ("What is the next best action for deals?", "Which deals need attention?"), ("What is a good next move in chess?",),
        topical=("deal", "deals", "crm", "chase", "attention")),
    "outreach-real-send-gate": Declared(
        S(r"(?P<h>real[- ]sends?)\b", r"(?P<h>outreach)\b.{0,30}\b(?:gate|send|auth)"),
        ("What do I need to set for the real send gate?",), ("I want to send a postcard to a friend",), topical=("revenue", "outreach", "send", "gate", "real", "set")),
    "add-connector": Declared(
        S(r"(?P<h>(?:add|connect|set up|install|use|build) (?:an?|my|another|a custom|custom) (?:\w+ )?(?:app|connector|integration|plugin|tool)s?)\b.{0,30}\b(?:list|listed|support|supported|available|custom|own|missing)",
          r"(?P<h>custom (?:connector|integration))"),
        ("Can I add a custom connector?", "How do I add an app or connector that isn't listed?"), ("Install all the windows updates please",), topical=("app", "connector", "listed", "list")),
    "wealth-assumption-drift": Declared(S(), (), (), topical=("plan", "plans", "wealth", "assumptions", "hold", "manager")),
    "vault-sealed": Declared(
        S(r"(?:vault|openbao)\b.{0,25}(?P<h>seal(?:ed)?)", r"(?P<h>unseal\w*)"),
        ("The vault is sealed, what do I do?",), ("Is the bank vault open on Saturday?", "Where do the pole vault events start?")),
}


#: entries that answer neighbouring questions: two of one family scoring close together is not an ambiguity (the best one answers); two of different families is.
FAMILIES: Tuple[Tuple[str, ...], ...] = (
    ("credentials", "secrets-to-model", "production-secrets", "secrets-where", "byo-oauth"),
    ("data-locality", "model-locality", "self-host", "offline-local-apps", "third-party-sharing"),
    ("governance", "proactive-governance-learning", "approvals-stay-pending", "governance-plane"),
    ("revoke", "connect-scope", "offline-local-apps", "add-connector"),
    ("arch-overview", "context-runtime", "redevops-rag", "mission-runtime", "discovery-runtime", "execution-planner", "agent-harness", "governance-plane", "projects-sidekick-arch"),
    ("proactive-overview", "priority-engine", "opportunity-vs-intervention", "crm-next-best-action", "support-resolution-intelligence", "projects-execution-risk-radar",
     "growth-trend-intelligence", "creator-intelligence", "outreach-intent-radar", "recruiting-fit-engine", "research-info-gain-planner", "knowledge-debt-radar",
     "knowledge-frontier", "analytics-anomaly-action", "wealth-assumption-drift", "proactive-governance-learning"),
    ("production-secrets", "vault-sealed", "secrets-where", "secrets-fetch", "secrets-override", "secrets-rotate", "approvals-stay-pending", "outreach-real-send-gate"),
    ("pick-apps", "mission-vs-workflow", "support-contact"),
)


def same_family(a: str, b: str) -> bool:
    return a == b or any(a in f and b in f for f in FAMILIES)


def keyword_cues(entry, needs: Dict[str, Tuple[str, ...]]) -> List[Cue]:
    """The mechanical conversion of a product entry's ``keywords``: ordinary words (in the product's own ``_NEEDS``) become weak cues with their companion words."""
    out: List[Cue] = []
    for kw in entry.keywords:
        if kw.isalpha() and len(kw) <= 5:
            rx = r"(?<![a-z0-9])(?P<h>" + re.escape(kw) + r"(?:s|es|d|ed|ing|ly)?)(?![a-z0-9])"
        else:
            rx = r"(?P<h>" + re.escape(kw) + r")"
        n = needs.get(kw)
        out.append(Cue(rx, strong=n is None, needs=tuple(n or ())))
    return out
