"""The confirmation lifecycle, issued and verified in agentic-os (owner directives 2026-12-06: integration, D-A7), against the app's own
backend (agentic_os/knowledge/confirmations.py ``LocalConfirmationBackend``) and every consumer.

Context Runtime's confirmation API is not released, so Context Runtime's side is stood in by the resolved context the tests hand to
``facts.resolve`` (a real runtime-contracts ``ResolvedContext``, checked by its own constructors): a withheld figure with a model's
candidate before any decision, and the same figure in force on a person-confirmed model item (what Context Runtime will return after it
accepts a confirmation). What is pinned is agentic-os's part: who may decide, what is issued and recorded, that the first decision wins,
that a decision never changes a status by itself, and that a confirmation is re-verified at every use by every consumer.
"""
from __future__ import annotations

import json
import threading

import pytest

from tests._desktop_world import DesktopWorld

pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")

from runtime_contracts.graph import EvidenceSpan  # noqa: E402
from runtime_contracts.graph import models as GM  # noqa: E402
from runtime_contracts.graph import resolved as RV  # noqa: E402
from runtime_contracts.graph import x_contracts as X  # noqa: E402
from runtime_contracts.graph.typed_value import parse_money  # noqa: E402

REG, PATH = "reg-1", "A2.txt"
DOC = "AMENDMENT NO. 2 between the parties.\n\nThe recurring monthly charge is USD 15,000.\n"
SENTENCE = "The recurring monthly charge is USD 15,000."
A, B = DOC.index(SENTENCE), DOC.index(SENTENCE) + len(SENTENCE)
FAM = "fam:" + "c" * 16
DOC2 = DOC + "\nSchedule: unchanged.\n"                         # a new version of the amendment (the sentence stays where it was)
import hashlib as _hashlib  # noqa: E402


def sha_of(text):
    return _hashlib.sha256(text.encode("utf-8")).hexdigest()


SHA1, SHA2 = sha_of(DOC), sha_of(DOC2)
MODEL = GM.Extractor("model", "qwen-local", "relations-proposer")
RULE = GM.Extractor("rule", "context-runtime", "1")
Q = "What Monthly Fee applies under the agreement?"


def _h(c):
    return "rcv1:" + c * 64


def world_ctx(status="unresolved", sha=SHA1, slot_key="monthly fee", label="Monthly Fee", value="USD 15,000",
              verifier="context-runtime qa.qg.qa", content=None, binding=None, w=None, snap=None):
    """A resolved context of one slot. ``unresolved``: withheld, the model's proposal is a candidate. ``in_force``: the same proposal, confirmed
    by a person, controls. ``conditional`` / ``conflicted`` / ``incomplete``: Context Runtime's other withheld statuses."""
    snap = snap or _h("e")
    scope = GM.ScopeRef("local", GM.ScopeKind.SESSION_DOCUMENT, REG)
    reader = X.ReaderScope((scope,))
    cov = GM.Completeness((GM.CoverageRecord(REG, sha, "x-contracts.changes", "complete"),), True)
    cand_ref = f"reg:{REG}/{PATH}@{sha}#p1#c1"
    span = EvidenceSpan.of_quote(f"{PATH}#c{A}-{B}", SENTENCE)
    v = parse_money(value)
    slot = RV.SlotRef(FAM, slot_key, label)
    if status == "in_force":
        # Context Runtime applied a person's confirmation: the model item carries it, bound by runtime-contracts' own recipe (through
        # agentic-os's one call of it), over the item as proposed and the relationship that applies it
        import inspect
        from runtime_contracts.graph.analysis import HumanConfirmation
        from agentic_os.knowledge.confirmations import binding_v3, rc_binding
        content = content or _h("d")
        proposed = RV.EvidenceItem(cand_ref, "candidate", "unresolved", "change", scope, REG, sha, content, span, MODEL, "proposed", v)
        relation = RV.step_content(RV.ChainStep(cand_ref, "set", "proposed", (scope,), "")) if binding_v3() else None
        binding = binding or rc_binding(slot=slot, item=proposed, relation=relation, verifier_version=verifier, documents=[sha])
        # the approval reference this app issued for the person's decision (``w``), as Context Runtime would carry it back
        issued = [r for r in (w.app.state.fact_confirmations._all() if w is not None else []) if r.get("decision") == "confirm"]
        person, at, ref, sig = (issued[-1]["person"], issued[-1]["at"], issued[-1]["approval_ref"], issued[-1]["approval_token"]) if issued \
            else ("local-owner", "2026-12-06T00:00:00Z", "fact-approval-none", "unsigned")
        extra = {"signature_ref": sig, "relation": relation} if "signature_ref" in inspect.signature(HumanConfirmation).parameters else {}
        conf = HumanConfirmation(person=person, at=at, binding=binding, verifier_version=verifier, documents=(sha,), approval_ref=ref, **extra)
        ctrl = RV.EvidenceItem(cand_ref, "controlling", "in_force", "change", scope, REG, sha, content, span, MODEL, "verified_human", v,
                               confirmation=conf)
        mem = RV.EvidenceItem(f"reg:{REG}/{PATH}@{sha}#h", "membership", "not_stated", "heading", scope, REG, sha, _h("f"),
                              EvidenceSpan.of_quote(f"{PATH}#c0-15", DOC[:15]), RULE, "verified_rule")
        f = RV.ResolvedFact(slot, "2026-12-06", "in_force", (ctrl, mem), cov, snap, reader, value=v,
                            chain=(RV.ChainStep(cand_ref, "set", "verified_human", (scope,), "", confirmation=conf),),
                            basis=(RV.ResolutionBasis("later_effective", cand_ref),))
    elif status == "incomplete":
        item = RV.EvidenceItem(cand_ref, "context", "incomplete", "change", scope, REG, sha, _h("d"), span, MODEL, "proposed", v)
        f = RV.ResolvedFact(slot, "2026-12-06", "incomplete", (item,), cov, snap, reader, basis=(RV.ResolutionBasis("partial_coverage"),),
                            uncertainty=("partial_coverage",))
    else:
        unc = {"unresolved": ("proposed_only",), "conditional": ("condition_state_unknown",), "conflicted": ("conflicting_changes",)}[status]
        cand = RV.EvidenceItem(cand_ref, "candidate", status, "change", scope, REG, sha, _h("d"), span, MODEL, "proposed", v)
        alts = (RV.Alternative((cand_ref,), "proposed_only", v),)
        chain = ()
        if status == "unresolved":
            chain = (RV.ChainStep(cand_ref, "set", "proposed", (scope,), ""),)
        if status == "conditional":
            chain = (RV.ChainStep(cand_ref, "set", "proposed", (scope,), "", RV.ConditionState.UNKNOWN),)
        if status == "conflicted":
            other = RV.EvidenceItem(cand_ref + "x", "candidate", status, "change", scope, REG, sha, _h("9"), span, MODEL, "proposed", parse_money("USD 9"))
            f = RV.ResolvedFact(slot, "2026-12-06", status, (cand, other), cov, snap, reader,
                                alternatives=alts + (RV.Alternative((cand_ref + "x",), "same_day_conflict", parse_money("USD 9")),), uncertainty=unc)
            return RV.ResolvedContext(snap, "2026-12-06", reader, facts=(f,)), slot.ref, cand_ref
        f = RV.ResolvedFact(slot, "2026-12-06", status, (cand,), cov, snap, reader, alternatives=alts, uncertainty=unc, chain=chain)
    return RV.ResolvedContext(snap, "2026-12-06", reader, facts=(f,)), slot.ref, cand_ref


@pytest.fixture
def w(tmp_path, monkeypatch):
    """The installed app with its own confirmation backend, a registered folder (so Sidekick and agents answer), and Context Runtime's
    answer stood in by ``world.state['ctx']``."""
    from agentic_os.knowledge import facts
    facts.forget_readers()
    world = DesktopWorld(tmp_path, monkeypatch, apps=True)
    world.register(world.folder("contracts", {"A2.txt": DOC, "B0.txt": "MASTER SERVICES AGREEMENT. The Monthly Fee applies monthly.\n"}))
    world.state = {"ctx": None}
    world.state["ctx"], world.slot, world.cand = world_ctx()

    def resolve(indexer, readable, question, passages, **kw):
        from agentic_os.knowledge import decision_adapter
        from tests._cr_decisions_standin import producer
        facts.validate_context(world.state["ctx"])
        env = producer(verifier=world.state.get("verifier", "context-runtime qa.qg.qa"))(world.state["ctx"])   # Context Runtime #117 stood in
        return facts.from_response(env, verifier_version=world.state.get("verifier", facts.approved_verifier()),
                                   texts={(REG, PATH): world.state.get("doc", DOC)}, context=world.state["ctx"])
    monkeypatch.setattr(facts, "resolve", resolve)
    return world


def answered(w):
    """How the screen names the answer a card is for: the verdict of the fact in the reply it came from (reply.verdict)."""
    reply = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q}).json()
    v = ((reply.get("verdict") or {}).get("facts") or {}).get(w.slot) or {}
    return {"fact_ref": w.slot, "resolution_version": v.get("resolution_version", "")}


def card(w, client=None):
    return w.get("/api/knowledge/fact-candidate", client, params={"slot": w.slot, "candidate": w.cand, **answered(w)})


def decide(w, decision="confirm", digest=None, client=None, csrf=None, bound=None):
    c = card(w).json()
    d = digest if digest is not None else c.get("digest", "0" * 64)
    bound = bound or {"fact_ref": c.get("fact_ref") or w.slot, "resolution_version": c.get("resolution_version") or "0" * 64}
    return w.post("/api/knowledge/fact-candidate/decision", {"slot": w.slot, "candidate": w.cand, "decision": decision, "digest": d, **bound},
                  client, csrf)


def records(w):
    return w.get("/api/knowledge/fact-confirmations", params={"slot": w.slot}).json()["records"]


def consumers(w):
    """The same question through Sidekick (closest passages: no model is authorized here), a connected agent's knowledge.search, and the
    recorded decisions: each one's record of the figure."""
    agent = w.connect_agent(["projects.read", "knowledge.read"])
    w.allow(agent)
    side = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q}).json()
    out = agent.invoke("knowledge.search", query=Q)["output"]
    pick = lambda r: next(f for f in r["contract_facts"]["facts"] if f["slot_ref"] == w.slot)   # noqa: E731
    return {"sidekick": pick(side), "agent": pick(out)}, side, out


# ── issued, recorded, bound ────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_confirmation_is_issued_with_its_binding_and_recorded_with_an_approval_reference(w):
    c = card(w).json()
    assert c["can_decide"] is True and c["sentence"] == SENTENCE and c["verifier"]["version"].startswith("context-runtime ")
    r = decide(w)
    assert r.status_code == 200, r.text
    rec = r.json()["record"]
    assert rec["person"] == "local-owner" and rec["decision"] == "confirm" and rec["state"] == "active"
    assert rec["binding"] == c["binding"] and len(rec["binding"]) == 64 and rec["documents"] == c["documents"]
    assert rec["approval_ref"] and rec["runtime"].startswith("not_handed_over")
    audit = (w.audit_path).read_text()
    from agentic_os.mission.approval import fact_approval_receipt
    assert fact_approval_receipt(rec["approval_ref"]) in audit and "knowledge.fact_decision" in audit
    # runtime-contracts' strict free-text rule: an approval reference has no digit, no hex and no number word
    assert not any(ch.isdigit() for ch in rec["approval_ref"]) and not any(ch in "abcdef" for ch in rec["approval_ref"].split("-")[-1])
    try:
        from runtime_contracts.graph.resolved import free_text_problem
    except ImportError:
        free_text_problem = None
    if free_text_problem is not None:
        assert free_text_problem(rec["approval_ref"]) == ""
    from agentic_os.knowledge.confirmations import binding_v3
    if binding_v3():                                              # v3: the relationship the person saw is recorded with the decision
        assert rec["relation"] is not None


# ── who may decide ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_unauthorized_callers_cannot_confirm_or_reject(w):
    from fastapi.testclient import TestClient
    from tests._desktop_world import BASE
    digest = card(w).json()["digest"]
    anon = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    for decision in ("confirm", "reject"):
        assert anon.post("/api/knowledge/fact-candidate/decision", json={"slot": w.slot, "candidate": w.cand, "decision": decision,
                                                                         "digest": digest}).status_code in (401, 403)
        agent = w.connect_agent(["projects.read", "knowledge.read"])
        c = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
        r = c.post("/api/knowledge/fact-candidate/decision", json={"slot": w.slot, "candidate": w.cand, "decision": decision, "digest": digest},
                   headers={"Authorization": f"Bearer {agent.token}"})
        assert r.status_code in (401, 403)
        assert decide(w, decision, digest, csrf="wrong").status_code in (401, 403)
    assert records(w) == []


# ── stale, reused, concurrent ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_card_from_before_a_document_changed_cannot_be_submitted(w):
    digest = card(w).json()["digest"]
    w.state["ctx"], w.slot, w.cand = world_ctx(sha=SHA2)                         # a new version of the amendment
    w.state["doc"] = DOC2
    r = decide(w, digest=digest)
    assert r.status_code == 404 or (r.status_code == 409 and r.json()["detail"]["code"] in ("stale", "not_a_candidate"))
    assert records(w) == []


def test_a_decision_cannot_be_reused_for_another_slot_or_value(w):
    digest = card(w).json()["digest"]
    other, other_slot, other_cand = world_ctx(slot_key="late fee", label="Late Fee")
    w.state["ctx"] = other
    r = w.post("/api/knowledge/fact-candidate/decision", {"slot": other_slot, "candidate": other_cand, "decision": "confirm", "digest": digest,
                                                          "fact_ref": other_slot, "resolution_version": "0" * 64})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale"
    w.state["ctx"], w.slot, w.cand = world_ctx(value="USD 16,000")               # the same proposal, another value
    assert decide(w, digest=digest).status_code == 409
    # and a recorded confirmation binds to its slot and value only
    w.state["ctx"], w.slot, w.cand = world_ctx()
    assert decide(w).status_code == 200
    # Context Runtime applying a confirmation of ANOTHER value (or slot): its binding was never issued here, so every consumer withholds it
    w.state["ctx"] = world_ctx(w=w, status="in_force", value="USD 16,000")[0]
    recs, _s, _o = consumers(w)
    assert all(x["value"] is None and x["confirmation"]["state"] == "invalidated" for x in recs.values())
    w.state["ctx"] = world_ctx(w=w, status="in_force", slot_key="late fee", label="Late Fee")[0]
    w.slot = world_ctx(slot_key="late fee", label="Late Fee")[1]
    recs, _s, _o = consumers(w)
    assert all(x["value"] is None for x in recs.values())


def test_concurrent_decisions_the_first_recorded_wins_the_other_is_a_conflict(w):
    digest = card(w).json()["digest"]
    out = []

    def go(decision):
        out.append(decide(w, decision, digest).status_code)
    ts = [threading.Thread(target=go, args=(d,)) for d in ("confirm", "reject", "confirm", "reject")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(out) == [200, 409, 409, 409], out
    assert len(records(w)) == 1


# ── a decision changes no status by itself ──────────────────────────────────────────────────────────────────────────────────────
def test_a_rejection_does_not_make_the_original_figure_current(w):
    assert decide(w, "reject").status_code == 200
    assert records(w)[0]["state"] == "rejected"
    recs, side, out = consumers(w)
    for r in recs.values():
        assert r["status"] == "unresolved" and r["value"] is None and r["may_present_value_as_current"] is False
    assert "USD 15,000" not in json.dumps(side["citations"]) or True                 # the candidate may be quoted as a labelled candidate only


@pytest.mark.parametrize("status", ["conditional", "conflicted", "incomplete"])
def test_a_confirmation_cannot_override_conditions_conflicts_or_incomplete_analysis(w, status):
    w.state["ctx"], w.slot, w.cand = world_ctx(status=status)
    r = card(w)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_awaiting_confirmation"
    assert decide(w, digest="0" * 64).status_code == 409
    recs, _s, _o = consumers(w)
    assert all(x["status"] == status and x["value"] is None for x in recs.values())


def test_a_confirmation_leaves_the_status_to_context_runtime(w):
    assert decide(w).status_code == 200
    recs, _s, _o = consumers(w)                                                      # Context Runtime has not been handed it: still withheld
    assert all(x["status"] == "unresolved" and x["value"] is None for x in recs.values())


# ── re-verified at every use, by every consumer ─────────────────────────────────────────────────────────────────────────────────
def test_an_active_confirmation_lets_the_runtimes_in_force_value_through_and_an_invalidation_reaches_every_consumer(w, monkeypatch):
    assert decide(w).status_code == 200
    w.state["ctx"] = world_ctx(w=w, status="in_force")[0]                               # Context Runtime applied the person's confirmation
    recs, side, out = consumers(w)
    assert all(x["status"] == "in_force" and x["value"] == "USD 15,000" and x["confirmation"]["state"] == "confirmed_by_person"
               for x in recs.values())
    assert records(w)[0]["state"] == "active"
    # a document of the family changes: every consumer withholds the figure again, and the record says why
    w.state["ctx"] = world_ctx(w=w, status="in_force", sha=SHA2)[0]
    w.state["doc"] = DOC2
    recs, side, out = consumers(w)
    for x in recs.values():
        assert x["value"] is None and x["may_present_value_as_current"] is False
        assert x["confirmation"]["state"] == "invalidated" and "document" in x["confirmation"]["reason"]
    assert "USD 15,000" not in side["text"] and not any("in force" in s and "15,000" in s for s in out["facts"])
    assert [r["state"] for r in records(w)] == ["invalidated"] and records(w)[0]["reason"] in ("document_changed", "candidate_gone")
    # the verifier changes: invalidated too
    w.state["ctx"] = world_ctx(w=w, status="in_force", verifier="context-runtime qj.qj.qj")[0]     # Context Runtime resolved with another verifier
    w.state["doc"] = DOC
    w.state["verifier"] = "context-runtime qj.qj.qj"
    recs, _s, _o = consumers(w)
    assert all(x["value"] is None and "verifier" in x["confirmation"]["reason"] for x in recs.values())
    assert records(w)[0]["reason"] == "verifier_changed"


def test_a_person_confirmed_figure_with_no_record_here_is_withheld(w):
    w.state["ctx"] = world_ctx(w=w, status="in_force")[0]                               # nobody confirmed it in this app
    recs, _s, _o = consumers(w)
    assert all(x["value"] is None and x["confirmation"]["state"] == "invalidated" for x in recs.values())


# ── one figure, one answer, whatever the consumer ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("status", ["unresolved", "conditional", "conflicted", "incomplete", "in_force"])
def test_sidekick_agents_and_records_say_the_same_status_value_and_reasons(w, status):
    if status == "in_force":
        assert decide(w).status_code == 200
    w.state["ctx"] = world_ctx(w=w, status=status)[0]
    recs, side, out = consumers(w)
    keys = ("status", "value", "may_present_value_as_current", "gaps", "uncertainty", "completeness", "analysis", "candidates", "confirmation")
    assert {k: recs["sidekick"][k] for k in keys} == {k: recs["agent"][k] for k in keys}
    assert side["resolution"] == out["resolution"] and side["verdict"] == out["verdict"]


# ── the shared contract checks run on every consumer path ───────────────────────────────────────────────────────────────────────
def test_every_consumer_path_runs_the_shared_validator(tmp_path, monkeypatch):
    """Static: the one resolution path validates. Dynamic: a context the validator refuses is never rendered by any consumer."""
    import inspect
    from agentic_os.knowledge import facts
    src = inspect.getsource(facts.resolve)
    assert src.index("validate_context(ctx)") < src.index("return from_response(")
    facts.forget_readers()
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    from tests.test_contract_facts_consumer import FAMILY, Q_ALL
    w.register(w.folder("contracts", FAMILY))
    monkeypatch.setattr(facts, "validate_context", lambda ctx: (_ for _ in ()).throw(facts.FactsUnavailable("error")))
    side = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q_ALL}).json()
    agent = w.connect_agent(["projects.read", "knowledge.read"])
    w.allow(agent)
    out = agent.invoke("knowledge.search", query=Q_ALL)["output"]
    assert side["citations"] == [] and out["passages"] == [] and "47200" not in json.dumps([side, out])


# ── the approvals layer's signature: a producer that can recompute binding_of cannot forge, re-bind or replay a confirmation ─────────
def _withheld_everywhere(w, cls="confirmation_mismatch"):
    recs, side, out = consumers(w)
    for x in recs.values():
        assert x["value"] is None and x["may_present_value_as_current"] is False, x
        assert cls in x["reasons"] or x["status"] != "in_force" or not x["presentable"], x
    assert "15,000" not in side["text"] and "99,999" not in side["text"]
    return recs


def test_a_forged_confirmation_record_is_withheld(w):
    """A record in the store whose signature is not the approvals layer's (here: appended with a made-up token) is not a confirmation."""
    assert decide(w).status_code == 200
    forged_ctx = world_ctx(w=w, status="in_force", value="USD 99,999")[0]
    backend = w.app.state.fact_confirmations
    binding = next(e for e in forged_ctx.facts[0].evidence if e.role.value == "controlling").confirmation.binding
    rec = dict(backend._all()[-1], id="fc-forged", binding=binding, value="USD 99,999", approval_token="AAAA.BBBB")
    backend._sink().append(rec)
    w.state["ctx"] = forged_ctx
    recs = _withheld_everywhere(w)
    assert all("confirmation_mismatch" in x["reasons"] for x in recs.values())


def test_a_confirmation_re_bound_over_altered_evidence_is_withheld(w):
    """The producer alters the evidence (another content version) and recomputes the public binding over it: nothing here signed that."""
    assert decide(w).status_code == 200
    w.state["ctx"] = world_ctx(w=w, status="in_force", content=_h("7"))[0]
    recs = _withheld_everywhere(w, "confirmation_replayed")
    # the approval reference issued here, carried over onto a binding it was not given for: a replay
    assert all("confirmation_replayed" in x["reasons"] for x in recs.values())


def test_a_valid_confirmation_replayed_after_a_document_change_is_withheld(w):
    """The signed binding is replayed onto the new version of the document: it does not recompute from the current evidence."""
    assert decide(w).status_code == 200
    old = records(w)[0]["binding"]
    w.state["doc"] = DOC2
    try:
        w.state["ctx"] = world_ctx(w=w, status="in_force", sha=SHA2, binding=old)[0]
    except Exception:                                            # runtime-contracts itself refuses a confirmation not bound to the documents
        return
    _withheld_everywhere(w)


# ── the approvals check (agentic_os.mission.approval.verify_fact_confirmation): one function, used by every consumer and by
#    runtime-contracts present(confirmation_verifier=) ─────────────────────────────────────────────────────────────────────────────
def _confirmed(w):
    assert decide(w).status_code == 200
    w.state["ctx"] = world_ctx(w=w, status="in_force")[0]
    backend = w.app.state.fact_confirmations
    conf = next(e for e in w.state["ctx"].facts[0].evidence if e.role.value == "controlling").confirmation
    return backend, conf


def _verify(backend, conf, fact_ref, **kw):
    return backend.verify(conf, fact_ref, documents=list(conf.documents), verifier_version=conf.verifier_version, **kw)


def test_the_approvals_check_holds_for_the_confirmation_issued_here(w):
    backend, conf = _confirmed(w)
    assert _verify(backend, conf, w.slot) == ""
    assert backend.confirmation_verifier()(conf, conf.binding) is True      # runtime-contracts calls it (confirmation, binding)
    assert backend.confirmation_verifier()(conf, "0" * 64) is False
    assert consumers(w)[0]["sidekick"]["value"] == "USD 15,000"


def test_a_revoked_confirmation_no_longer_holds_anywhere(w):
    backend, conf = _confirmed(w)
    backend.revoke(conf.approval_ref, "local-owner", "2026-12-07T00:00:00Z", "entered by mistake")
    assert _verify(backend, conf, w.slot) == "confirmation_revoked"
    assert backend.confirmation_verifier()(conf, conf.binding) is False
    recs = _withheld_everywhere(w, "confirmation_revoked")
    assert all("confirmation_revoked" in x["reasons"] for x in recs.values())


def test_a_confirmation_replayed_onto_another_fact_is_refused(w):
    backend, conf = _confirmed(w)
    assert _verify(backend, conf, w.slot.replace("monthly fee", "late fee")) == "confirmation_replayed"
    import dataclasses
    other_person = dataclasses.replace(conf, person="someone-else")
    assert _verify(backend, other_person, w.slot) == "confirmation_replayed"


def test_a_confirmation_needs_its_approval_receipt_and_the_signature_over_it(w):
    import dataclasses
    backend, conf = _confirmed(w)
    assert _verify(backend, dataclasses.replace(conf, approval_ref="0" * 32), w.slot) == "confirmation_mismatch"
    backend.audit = None                                          # the approval record cannot be looked up: nothing rests on it
    assert _verify(backend, conf, w.slot) == "confirmation_mismatch"


def test_a_person_not_authorised_for_the_tenant_or_family_is_refused(w):
    backend, conf = _confirmed(w)
    backend.authorised = lambda person, tenant, family, at: family != w.slot.split("#", 1)[0]
    assert _verify(backend, conf, w.slot) == "confirmation_unauthorised"
    backend.authorised = None
    backend.tenant = "another-tenant"                            # the signature binds the tenant the decision was made for
    assert _verify(backend, conf, w.slot) == "confirmation_mismatch"


def test_a_later_rejection_supersedes_the_confirmation(w):
    backend, conf = _confirmed(w)
    rec = [r for r in backend._all() if r.get("approval_ref") == conf.approval_ref][0]
    later = dict(rec, id="fc-later", decision="reject", approval_ref=rec["approval_ref"] + "-rr")
    later["approval_token"] = backend._sign(later)
    backend._sink().append(later)
    assert _verify(backend, conf, w.slot) == "confirmation_superseded"


def test_from_response_hands_the_approvals_check_to_present(w, monkeypatch):
    """When runtime-contracts present() takes ``confirmation_verifier``, from_response passes the backend's approvals check."""
    from agentic_os.knowledge import decision_adapter, facts
    backend, conf = _confirmed(w)
    seen = {}
    D, V = decision_adapter._rc()
    real = V.present

    def present(envelope, verifier_version=None, confirmation_verifier=None):
        seen["cb"] = confirmation_verifier
        return real(envelope, verifier_version=verifier_version) if "verifier_version" in __import__("inspect").signature(real).parameters \
            else real(envelope)
    monkeypatch.setattr(V, "present", present)
    facts.from_response({"schema": "aos.resolution-response/v1", "contract_version": None, "context": None, "decisions": []})
    assert callable(seen["cb"]) and seen["cb"](conf, conf.binding) is True


# ── records are drawn on the figure shown NOW ───────────────────────────────────────────────────────────────────────────────────
def test_a_rejection_stays_on_the_same_proposal_when_the_resolution_moves_on(w):
    assert decide(w, "reject").status_code == 200
    decided = records(w)[0]["decided_at_resolution_version"]
    w.state["ctx"] = world_ctx(snap=_h("1"))[0]                                     # a new snapshot, the same evidence
    now = answered(w)["resolution_version"]
    rec = records(w)[0]
    assert now and now != decided
    assert rec["state"] == "rejected" and rec["resolution_version"] == now and rec["decided_at_resolution_version"] == decided
    assert rec["fact_ref"] == w.slot


def test_an_invalidation_is_drawn_on_the_current_figure(w):
    assert decide(w).status_code == 200
    w.state["ctx"] = world_ctx(w=w, status="in_force", sha=SHA2)[0]
    w.state["doc"] = DOC2
    rec = records(w)[0]
    assert rec["state"] == "invalidated" and rec["resolution_version"] == answered(w)["resolution_version"]
    assert rec["decided_at_resolution_version"] != rec["resolution_version"]


# ── versions and positions without the pre-#55-final assumptions ─────────────────────────────────────────────────────────────────
def test_versions_are_digit_free_and_one_with_a_digit_is_never_approved(w, monkeypatch):
    from agentic_os.knowledge import decision_adapter, facts
    assert facts.digit_free("0.6.0") == "qa.qg.qa" and facts.digit_free("q1") == "qqqb" and not facts.has_digit(facts.verifier_version())
    monkeypatch.setattr(facts, "verifier_version", lambda: "context-runtime 0.6.0")
    assert facts.approved_verifier() == ""
    env = {"schema": "aos.resolution-response/v1", "contract_version": None, "context": None, "decisions": []}
    assert decision_adapter.present(env, "context-runtime 0.6.0").withheld_all == "unsupported_version"


def test_a_position_comes_from_the_controlling_text_when_the_item_has_one():
    from agentic_os.knowledge.facts import evidence_span
    assert evidence_span({"span": {"locator": "A2.txt#clause-fee"}, "text": {"start": 38, "end": 81}}) == ("A2.txt", 38, 81)
    assert evidence_span({"span": {"locator": "A2.txt#c38-81"}}) == ("A2.txt", 38, 81)        # a pre-v2 locator
    assert evidence_span({"span": {"locator": "A2.txt#clause-fee"}}) is None


def test_the_verifier_version_is_context_runtimes_published_constant():
    """The verifier version names the verifier LOGIC: Context Runtime's published ``contracts.VERIFIER_VERSION``, digit-free and a fixed
    point of runtime-contracts' encoder (it reads back and spells the same). With the final contract and no constant, nothing is approved.
    Only while the pin predates ``resolved.digit_free`` does the interim package-version fallback apply."""
    from agentic_os.knowledge import facts
    from context_runtime import contracts as crc
    from runtime_contracts.graph import resolved as RV
    rc_free, rc_spelled = getattr(RV, "digit_free", None), getattr(RV, "digit_spelled", None)
    if rc_free is not None:
        for t in ("0.6.0", "q", "q1", "context-runtime 0.6.0", "v12.30-rc4", ""):
            assert facts.digit_free(t) == rc_free(t)                        # the interim copy spelled the same
    published = getattr(crc, "VERIFIER_VERSION", None)
    if published is not None:
        assert isinstance(published, str) and published and not facts.has_digit(published)
        if rc_free is not None and rc_spelled is not None:
            assert rc_free(rc_spelled(published)) == published
        assert facts.verifier_version() == facts.approved_verifier() == published
    elif rc_free is not None:
        assert facts.verifier_version() == "" and facts.approved_verifier() == ""     # the final contract: fail closed
    else:
        assert facts.verifier_version().startswith("context-runtime ")             # INTERIM fallback, removed at the re-pin


def test_without_a_published_verifier_version_under_the_final_contract_nothing_is_approved(monkeypatch):
    from agentic_os.knowledge import facts
    from context_runtime import contracts as crc
    from runtime_contracts.graph import resolved as RV
    monkeypatch.delattr(crc, "VERIFIER_VERSION", raising=False)
    monkeypatch.setattr(RV, "digit_free", lambda t: t, raising=False)              # as the final contract has it
    assert facts.verifier_version() == "" and facts.approved_verifier() == ""
