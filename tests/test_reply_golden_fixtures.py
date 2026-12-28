"""Golden replies of the contract-fact surfaces, made by the real projects_api code paths (owner directive after the fourth #58 review).

The files in ``tests/fixtures/reply_shapes/`` are the exact JSON the installed app returns over the real Context Runtime (a scripted model
proposes the amendment's Monthly Fee; a person confirms it; Context Runtime applies it): a Sidekick reply and a connected agent's
knowledge.search while the figure waits for a person, the confirmation card, the decision, the records and an answer export once the
figure is in force. Nothing is substituted: the clock, record and receipt ids, approval-token nonces and the folder's registration id
are made deterministic BEFORE anything is computed, so bindings, resolution versions and signatures in the files are the real ones and
recompute. The Projects UI's tests (P3b) read these same files, so a change of shape fails on both sides.

"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")

from tests.test_fact_confirmation_lifecycle import MSA, Q, SENTENCE, am, answered, fact  # noqa: E402
from tests._scripted_proposer import proposer, set_value  # noqa: E402

DIR = Path(__file__).resolve().parent / "fixtures" / "reply_shapes"
FROZEN_AT = 1796601600.0                                                   # 2026-12-07T00:00:00Z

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
    from agentic_os import local_time                                     # the person's clock is on UTC (the app's sentence names the person's zone)
    monkeypatch.setattr(local_time, "resolve", lambda tz=None, offset_minutes=None: local_time.Zone("UTC", dt.timezone.utc))

    class _DT(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.fromtimestamp(FROZEN_AT, tz or dt.timezone.utc)
    monkeypatch.setattr(facts_api, "_dt", types.SimpleNamespace(datetime=_DT, timezone=dt.timezone))
    counter = itertools.count(1)
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(counter)))
    nonce = itertools.count(1)
    monkeypatch.setattr(approval._secrets, "token_hex", lambda n=16: format(next(nonce), "0%dx" % (2 * n)))
    # Context Runtime's clocks (the analysis and record times) and the date a question is asked on
    from context_runtime.contracts import confirm as cr_confirm, graph as cr_graph, index as cr_index, scope as cr_scope
    stamp = dt.datetime.fromtimestamp(FROZEN_AT, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for mod in (cr_confirm, cr_graph, cr_index):
        monkeypatch.setattr(mod, "_now", lambda: stamp)
    for mod in (cr_graph, cr_scope):
        monkeypatch.setattr(mod, "datetime", _DT)
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "today", lambda: stamp[:10])
    from agentic_os import desktop_sources
    import hashlib
    monkeypatch.setattr(desktop_sources, "registration_ident",            # the folder's id from its name, not its temporary path
                        lambda project_id, real_path: hashlib.sha256(f"{project_id}\n{os.path.basename(real_path)}".encode()).hexdigest()[:12])


@pytest.fixture
def w(tmp_path, monkeypatch, frozen):
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "PROPOSER", proposer(set_value("monthly fee", "USD 15,000")))
    facts.forget_readers()
    from tests._desktop_world import DesktopWorld
    world = DesktopWorld(tmp_path, monkeypatch, apps=True)
    world.dir = world.folder("contracts", {"msa.txt": MSA, "a1.txt": am(SENTENCE)})
    world.register(world.dir)
    rec = fact(world)
    world.slot, world.cand = rec["fact_ref"], rec["confirmation"]["proposed"][0]["ref"]
    yield world
    facts.forget_readers()


def test_the_golden_replies_are_what_the_real_routes_return(w):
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
    from context_runtime.contracts.confirm import Shown, binding_of
    card_file = json.loads((DIR / "card.json").read_text(encoding="utf-8"))
    decision_file = json.loads((DIR / "decision.json").read_text(encoding="utf-8"))
    sh = card_file["shown"]
    shown = Shown(**{**sh, "extractor": tuple(sh["extractor"]), "family_documents": tuple(tuple(x) for x in sh["family_documents"])})
    assert binding_of(shown) == card_file["binding"] == decision_file["record"]["binding"]
    assert w.app.state.fact_confirmations.signature_ok(decision_file["record"])

    recs = w.get("/api/knowledge/fact-confirmations", params={"slot": w.slot})
    assert recs.status_code == 200
    _check("records", recs.json())

    export = w.post("/api/knowledge/answer-export", {"project": "main", "question": Q})
    assert export.status_code == 200, export.text
    assert set(export.json()) == EXPORT_MEMBERS
    _check("export", export.json())
    assert facts.document_answers_enabled()


def test_the_golden_replies_withheld_before_any_check_say_the_reason_and_what_to_do(w, monkeypatch):
    """The reply the person gets when every figure is withheld before any is checked: a document changed on disk (the real path), and the
    fault-injection build's timeout. Both carry no envelope (``resolution`` is null), so a screen must take the reason from
    ``contract_facts_withheld`` (its words and recovery), not from an envelope check (the Projects UI's P3b tests read these files)."""
    import sys
    import types
    from agentic_os.knowledge import test_faults
    (w.dir / "a1.txt").write_text(am(SENTENCE).replace("Monthly Fee", "Monthly Fee (as amended)"), encoding="utf-8")
    r = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q})
    assert r.status_code == 200, r.text[:500]
    side = r.json()
    assert side["resolution"] is None and side["contract_facts_withheld"]["reason"] == "not_processed", side.get("contract_facts_withheld")
    held = side["contract_facts_withheld"]
    assert held["words"] in side["text"] and held["recovery"] and held["recovery"] in side["text"]
    _check("sidekick_reply_withheld_not_processed", side)

    mod = types.ModuleType("agentic_os.knowledge._test_build")
    mod.ENABLED = True
    monkeypatch.setitem(sys.modules, "agentic_os.knowledge._test_build", mod)
    import time as _t
    for _ in range(100):                                                 # the changed document is read again in the background first
        if w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q}).json().get("contract_facts_withheld") is None:
            break
        _t.sleep(0.1)
    test_faults.set_faults(["timeout"])
    try:
        side = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q}).json()
    finally:
        test_faults.set_faults([])
    assert side["resolution"] is None and side["contract_facts_withheld"]["reason"] == "timeout"
    assert side["contract_facts_withheld"]["recovery"] == "Ask again." and "Ask again." in side["text"]
    _check("sidekick_reply_withheld_timeout", side)
