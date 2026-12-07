"""A person confirms or rejects a model-proposed contract figure (owner decision D-A7: "allow, after a person confirms").

Pinned here:

* the card a person reviews: the sentence exactly as the document has it (re-grounded), the document, the slot, the value, the model, the
  verifier, the checks as returned; refused for a figure that is not waiting for a person, a ref that is not a model proposal, and a
  sentence that no longer re-grounds;
* the decision: the person is the validated session and the time is the server's clock (never the body); a digest that is not the
  current card is refused (409 stale); the backend receives exactly what was shown;
* authorization is enforced SERVER-SIDE, not by a hidden button: no session -> 401; an agent's bearer token -> refused; under the
  production profile an agent's execution authorization never passes the human_only decision route;
* everything is off while document answers are off, and unavailable (and not offered in /api/desktop) without a backend (TODO(P5)).
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Sequence

import pytest
from fastapi.testclient import TestClient

from tests._desktop_world import BASE, DesktopWorld

pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")

from runtime_contracts.graph import EvidenceSpan  # noqa: E402
from runtime_contracts.graph import models as GM  # noqa: E402
from runtime_contracts.graph import resolved as RV  # noqa: E402
from runtime_contracts.graph import x_contracts as X  # noqa: E402
from runtime_contracts.graph.typed_value import parse_money  # noqa: E402

REG, PATH, SHA = "reg-1", "A2.txt", "b" * 64
BASE_PATH, BASE_SHA = "B0.txt", "a" * 64
DOC = "AMENDMENT NO. 2 ...\n\nThe recurring monthly charge is USD 15,000.\n"
SENTENCE = "The recurring monthly charge is USD 15,000."
A, B = DOC.index(SENTENCE), DOC.index(SENTENCE) + len(SENTENCE)
CAND = f"reg:{REG}/{PATH}@{SHA}#p1#c1"
FAM = "fam:" + "c" * 16


def _hash(n: str) -> str:
    return "rcv1:" + n * 64


def _fact(status: str = "unresolved", verification: str = "proposed", sentence: str = SENTENCE):
    scope = GM.ScopeRef("local", GM.ScopeKind.SESSION_DOCUMENT, REG)
    reader = X.ReaderScope((scope,))
    cov = GM.Completeness((GM.CoverageRecord(REG, BASE_SHA, "x-contracts.changes", "complete"),
                           GM.CoverageRecord(REG, SHA, "x-contracts.changes", "complete")), True)
    value = parse_money("USD 15,000")
    loc = f"{PATH}#c{A}-{B}"
    model = GM.Extractor("model", "qwen-local", "relations-proposer")
    cand = RV.EvidenceItem(CAND, "candidate", status, "change", scope, REG, SHA, _hash("d"), EvidenceSpan.of_quote(loc, sentence), model,
                           verification, value)
    slot = RV.SlotRef(FAM, "monthly fee", "Monthly Fee")
    f = RV.ResolvedFact(slot, "2026-12-06", status, (cand,), cov, _hash("e"), reader,
                        alternatives=(RV.Alternative((CAND,), "proposed_only", value),), uncertainty=("proposed_only",))
    return RV.ResolvedContext(_hash("e"), "2026-12-06", reader, facts=(f,)), slot.ref


class Fake:
    """Stands in for Context Runtime's person-confirmation API (TODO(P5)): records what it was handed, reports a state per record."""

    def __init__(self):
        self.decisions: List[Any] = []
        self.state = "active"

    def decide(self, d):
        self.decisions.append(d)
        return {"slot_ref": d.slot_ref, "candidate_ref": d.candidate_ref, "decision": d.decision, "person": d.person, "at": d.at,
                "state": self.state, "binding": d.digest, "verifier_version": "2", "documents": d.card["documents"]}

    def records(self, slot_refs: Sequence[str]) -> List[Dict[str, Any]]:
        return [{**self._row(d), "secret_internal": "x"} for d in self.decisions if d.slot_ref in slot_refs]

    def _row(self, d):
        row = {"slot_ref": d.slot_ref, "candidate_ref": d.candidate_ref, "decision": d.decision, "person": d.person, "at": d.at, "state": self.state}
        if self.state == "invalidated":
            row["reason"] = "document_changed"
        return row


@pytest.fixture
def w(tmp_path, monkeypatch):
    from agentic_os.knowledge import facts
    world = DesktopWorld(tmp_path, monkeypatch)
    world.fake = Fake()
    world.app.state.fact_confirmations = world.fake
    world.ctx, world.slot = _fact()

    def resolve(indexer, readable, question, passages, **kw):
        from agentic_os.knowledge import decision_adapter
        from tests._cr_decisions_standin import producer
        env = producer()(world.ctx)
        return facts.from_response(env, verifier_version=facts.approved_verifier(), texts={(REG, PATH): DOC}, context=world.ctx)
    monkeypatch.setattr(facts, "resolve", resolve)
    monkeypatch.setattr(facts, "reader_registrations_for_person", lambda *a: [])
    return world


def answered(w):
    """How the screen names the answer a card is for: the fact_ref and resolution_version of its verdict (reply.verdict)."""
    from agentic_os.knowledge import facts
    res = facts.resolve(None, [], [w.slot], [])
    v = res.presented.verdict(w.slot) if res.presented is not None else None
    return {"fact_ref": w.slot, "resolution_version": ((v.decision or {}) if v is not None else {}).get("resolution_version") or "0" * 64}


def card(w, client=None, **q):
    named = {k: v for k, v in q.items() if k in ("fact_ref", "resolution_version", "as_of", "snapshot_id")}
    params = {"slot": w.slot, "candidate": CAND, **({} if named else answered(w)), **q}
    return w.get("/api/knowledge/fact-candidate", client, params=params)


def decide(w, decision="confirm", digest=None, client=None, csrf=None, **extra):
    c = card(w).json()
    d = digest if digest is not None else c.get("digest", "0" * 64)
    bound = {"fact_ref": c.get("fact_ref") or w.slot, "resolution_version": c.get("resolution_version") or "0" * 64}
    return w.post("/api/knowledge/fact-candidate/decision", {"slot": w.slot, "candidate": CAND, "decision": decision, "digest": d, **bound, **extra},
                  client, csrf)


def test_the_card_shows_the_sentence_document_slot_value_model_verifier_and_checks(w):
    r = card(w)
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["sentence"] == SENTENCE and c["file"] == PATH and c["slot"] == "Monthly Fee" and c["value"] == "USD 15,000"
    assert c["model"] == {"kind": "model", "id": "qwen-local", "version": "relations-proposer"} and c["verification"] == "proposed"
    assert "verifier" in c and c["checks"]["status"] == "unresolved" and c["checks"]["uncertainty"] == ["proposed_only"]
    # the documents the decision was resolved from (its inputs), and the decision it is bound to
    assert c["documents"] == [SHA] and len(c["digest"]) == 64 and c["can_decide"] is True
    assert c["fact_ref"] == w.slot and len(c["resolution_version"]) == 64


def test_a_decision_records_the_session_person_and_the_servers_time_never_the_body(w):
    before = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)
    assert decide(w, person="mallory", at="2001-01-01T00:00:00Z").status_code == 422      # identity and time are not the caller's to say
    r = decide(w)
    assert r.status_code == 200, r.text
    [d] = w.fake.decisions
    assert d.person == "local-owner" and d.decision == "confirm" and d.card["sentence"] == SENTENCE
    at = _dt.datetime.strptime(d.at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    assert before <= at <= _dt.datetime.now(_dt.timezone.utc)
    assert r.json()["record"]["binding"] == d.digest == card(w).json()["digest"]


def test_reject_is_recorded_too(w):
    assert decide(w, "reject").status_code == 200 and w.fake.decisions[0].decision == "reject"
    assert decide(w, "maybe").status_code == 422


def test_a_digest_that_is_not_the_current_card_is_refused(w):
    shown = card(w).json()["digest"]
    w.ctx, w.slot = _fact()                                         # same figure, but the context moved on (a new snapshot) ...
    w.ctx = RV.ResolvedContext(_hash("f"), w.ctx.as_of, w.ctx.reader_scope, facts=())  # ... and the figure is gone
    assert decide(w, digest=shown).status_code == 404
    w.ctx, w.slot = _fact()
    r = decide(w, digest="0" * 64)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale" and not w.fake.decisions


def test_only_a_model_proposal_of_a_withheld_figure_can_be_decided(w):
    assert card(w, candidate="reg:other#x").json()["detail"]["code"] == "not_a_candidate"
    w.ctx, _ = _fact(sentence="something else entirely")                 # the sentence no longer re-grounds in the indexed document
    assert card(w).json()["detail"]["code"] == "not_grounded"


def test_records_are_read_back_with_the_backends_state_and_nothing_else(w):
    decide(w)
    w.fake.state = "invalidated"
    rows = w.get("/api/knowledge/fact-confirmations", params=[("slot", w.slot)]).json()["records"]
    # stamped against the CURRENT decision of the fact (what the screen shows now); the version it was decided at is history
    assert rows == [{"slot_ref": w.slot, "candidate_ref": CAND, "decision": "confirm", "person": "local-owner", "at": rows[0]["at"],
                     "state": "invalidated", "reason": "document_changed", "fact_ref": w.slot,
                     "resolution_version": answered(w)["resolution_version"], "decided_at_resolution_version": None}]


# ── authorization: enforced by the server, not by a hidden button ─────────────────────────────────────────────────────────────
def test_without_the_persons_session_every_route_is_refused(w):
    bare = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    assert card(w, bare).status_code in (401, 403)
    r = bare.post("/api/knowledge/fact-candidate/decision", json={"slot": w.slot, "candidate": CAND, "decision": "confirm", "digest": "0" * 64})
    assert r.status_code in (401, 403)
    assert bare.get("/api/knowledge/fact-confirmations", params=[("slot", w.slot)]).status_code in (401, 403)
    assert not w.fake.decisions


def test_a_decision_without_the_sessions_csrf_token_is_refused(w):
    assert decide(w, csrf="wrong").status_code in (401, 403) and not w.fake.decisions


def test_a_connected_agent_cannot_confirm_with_its_token(w):
    agent = w.connect_agent(["projects.read", "knowledge.read"])          # the most an agent can be given here
    c = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    r = c.post("/api/knowledge/fact-candidate/decision", headers={"Authorization": f"Bearer {agent.token}"},
               json={"slot": w.slot, "candidate": CAND, "decision": "confirm", "digest": card(w).json()["digest"]})
    assert r.status_code in (401, 403) and not w.fake.decisions
    out = agent.invoke("knowledge.confirm_fact_candidate")                              # no such capability on the agent surface
    assert out.get("status") != "ok" and not w.fake.decisions


def test_the_decision_route_is_human_only_with_the_decide_permission():
    from agentic_os.app_kit.route_authz import AuthzContext, decide as authz
    from agentic_os.projects import facts_api
    pol = facts_api.policies()[facts_api.DECISION_ROUTE]
    assert pol.access == "human_only" and pol.permission == "writes:decide"
    agent = AuthzContext(kind="agent", subject="lease-1", claims={"lease_id": "lease-1"})
    service = AuthzContext(kind="service", subject="svc", permissions=("*",))
    for who in (agent, service, AuthzContext()):
        assert authz(pol, who, {}, app_name="projects")[0] is False


def test_the_decision_route_is_registered_with_its_policy(w):
    from agentic_os.projects import facts_api
    assert w.app.state.route_policies[facts_api.DECISION_ROUTE].access == "human_only"


# ── off and unavailable ──────────────────────────────────────────────────────────────────────────────────────────────────
def test_off_while_document_answers_are_off(w, monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_DOCUMENT_ANSWERS", "0")
    r = card(w)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "document_answers_off"
    assert decide(w, digest="0" * 64).status_code == 409 and not w.fake.decisions
    assert w.get("/api/desktop").json()["fact_confirmation"] is False


def test_unavailable_and_not_offered_without_a_backend(w):
    assert w.get("/api/desktop").json()["fact_confirmation"] is True
    w.app.state.fact_confirmations = None
    assert card(w).status_code == 503 and decide(w, digest="0" * 64).status_code == 503
    assert w.get("/api/desktop").json()["fact_confirmation"] is False


def test_the_backend_is_local_where_the_app_keeps_records(tmp_path):
    """The desktop issues and verifies confirmations itself (agentic_os/knowledge/confirmations.py); a build with no per-user records has none."""
    from agentic_os.knowledge import confirmations
    assert confirmations.default_backend() is None
    assert isinstance(confirmations.default_backend(str(tmp_path / "fact-decisions.jsonl")), confirmations.LocalConfirmationBackend)


def test_a_card_names_the_answer_it_is_for_and_a_stale_one_is_refused(w):
    assert w.get("/api/knowledge/fact-candidate", None, params={"slot": w.slot, "candidate": CAND}).status_code == 422
    good = answered(w)
    assert card(w, **good).status_code == 200
    stale = dict(good, resolution_version=("0" if good["resolution_version"][0] != "0" else "1") + good["resolution_version"][1:])
    r = card(w, **stale)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale"
    # by the answer's date and snapshot: the snapshot of another state of the documents is stale
    r = card(w, as_of="2026-12-06", snapshot_id="rcv1:" + "0" * 64)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale"
    assert card(w, as_of="not-a-date", snapshot_id="x").status_code == 422
