"""Golden replies of the contract-fact surfaces, made by the real projects_api code paths (owner directive after the fourth #58 review).

The files in ``tests/fixtures/reply_shapes/`` are the exact JSON the installed app returns: a Sidekick reply, a connected agent's
knowledge.search, a confirmation card, a decision, the records and an answer export. Nothing that feeds a hash is substituted: the clock,
record and receipt ids and approval-token nonces are made deterministic BEFORE anything is computed (a fixed clock, counted uuids, a seeded
nonce), so bindings, resolution versions and signatures in the files are the real ones and recompute. The only substitution is the
registration id of the test's temporary folder (``src-<12 hex>-<n>``, derived from the folder's path; it feeds no hash). The Projects
UI's tests (P3b) read these same files, so a change of shape fails on both sides.

"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")

from tests.test_fact_confirmation_lifecycle import Q, answered, w, world_ctx  # noqa: E402,F401 - w is the fixture

DIR = Path(__file__).resolve().parent / "fixtures" / "reply_shapes"
#: the registration ids of the test's temporary folders (from the folder's path, which differs per run; no hash is computed over it)
_VOLATILE_TEXT = ((re.compile(r"\bsrc-[0-9a-f]{12}-\d+\b"), "src-<volatile>"),)
FROZEN_AT = 1796601600.0                                                   # 2026-12-06T12:00:00Z

#: the members a reply from the person's documents carries, and nothing else beside the envelope (the UI withholds everything otherwise)
SIDEKICK_MEMBERS = {"text", "topic", "grounded", "extractive", "model_selected", "citations", "notes", "provenance", "app_state", "contract_facts",
                    "resolution", "verdict", "actions", "model_selection", "model_answer_withheld", "contract_facts_withheld"}
AGENT_SEARCH_MEMBERS = {"passages", "facts", "contract_facts", "resolution", "verdict"}
EXPORT_MEMBERS = {"schema", "question", "citations", "facts", "contract_facts", "resolution", "verdict"}


def _scrub(x):
    if isinstance(x, dict):
        return {k: _scrub(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_scrub(v) for v in x]
    if isinstance(x, str):
        for rx, to in _VOLATILE_TEXT:
            x = rx.sub(to, x)
    return x


def _check(name: str, value) -> None:
    path = DIR / f"{name}.json"
    got = _scrub(value)
    if os.environ.get("AOS_WRITE_REPLY_GOLDENS") == "1":
        DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(got, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    assert path.exists(), f"{path.name} is missing: run with AOS_WRITE_REPLY_GOLDENS=1 and commit it"
    assert json.loads(path.read_text(encoding="utf-8")) == got, f"{path.name}: the reply shape changed; regenerate and tell the UI (P3b)"


@pytest.fixture
def frozen(monkeypatch):
    """Deterministic inputs, set before anything is computed: the clock of every module that stamps a time, uuid4 (record and receipt
    ids) and the approval-token nonce."""
    import datetime as dt
    import itertools
    import types
    import uuid
    from agentic_os.evidence_query import audit
    from agentic_os.mission import approval
    from agentic_os.projects import app_state, facts_api
    import time as _time

    class _Clock:                                                          # the time module, with time() frozen
        def __getattr__(self, name):
            return getattr(_time, name)

        @staticmethod
        def time():
            return FROZEN_AT
    clock = _Clock()
    for mod in (audit, approval, app_state):
        monkeypatch.setattr(mod, "time", clock)

    class _DT(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.fromtimestamp(FROZEN_AT, tz or dt.timezone.utc)
    monkeypatch.setattr(facts_api, "_dt", types.SimpleNamespace(datetime=_DT, timezone=dt.timezone))
    counter = itertools.count(1)
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(counter)))
    nonce = itertools.count(1)
    monkeypatch.setattr(approval._secrets, "token_hex", lambda n=16: format(next(nonce), "0%dx" % (2 * n)))


def test_the_golden_replies_are_what_the_real_routes_return(w, frozen):
    from agentic_os.knowledge import facts
    r = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q})
    assert r.status_code == 200, r.text[:500]
    side = r.json()
    assert set(side) <= SIDEKICK_MEMBERS and {"resolution", "verdict", "contract_facts"} <= set(side), sorted(set(side) - SIDEKICK_MEMBERS)
    assert "resolved_context" not in side and side["resolution"]["schema"] == "aos.resolution-response/v1"
    _check("sidekick_reply", side)

    agent = w.connect_agent(["projects.read", "knowledge.read"])
    w.allow(agent)
    out = agent.invoke("knowledge.search", query=Q)["output"]
    assert set(out) == AGENT_SEARCH_MEMBERS, sorted(set(out) ^ AGENT_SEARCH_MEMBERS)
    _check("agent_search", out)

    named = answered(w)
    card = w.get("/api/knowledge/fact-candidate", params={"slot": w.slot, "candidate": w.cand, **named})
    assert card.status_code == 200, card.text
    _check("card", card.json())

    c = card.json()
    decision = w.post("/api/knowledge/fact-candidate/decision", {"slot": w.slot, "candidate": w.cand, "decision": "confirm",
                                                               "digest": c["digest"], "fact_ref": c["fact_ref"],
                                                               "resolution_version": c["resolution_version"]})
    assert decision.status_code == 200, decision.text
    _check("decision", decision.json())
    # the hashed members in the files are real: the card's binding recomputes from what it carries, and the decision's approval token
    # verifies over its record
    from agentic_os.knowledge.confirmations import binding_of
    card_file = json.loads((DIR / "card.json").read_text(encoding="utf-8"))
    decision_file = json.loads((DIR / "decision.json").read_text(encoding="utf-8"))
    assert binding_of(card_file) == card_file["binding"] == decision_file["record"]["binding"]
    assert w.app.state.fact_confirmations.signature_ok(decision_file["record"])

    w.state["ctx"] = world_ctx(w=w, status="in_force")[0]                    # Context Runtime applied the person's confirmation
    recs = w.get("/api/knowledge/fact-confirmations", params={"slot": w.slot})
    assert recs.status_code == 200
    _check("records", recs.json())

    export = w.post("/api/knowledge/answer-export", {"project": "main", "question": Q})
    assert export.status_code == 200, export.text
    assert set(export.json()) == EXPORT_MEMBERS
    _check("export", export.json())
    assert facts.document_answers_enabled()
