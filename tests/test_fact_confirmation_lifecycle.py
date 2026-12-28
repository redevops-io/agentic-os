"""The confirmation lifecycle end to end (owner directives 2026-12-06: integration, D-A7), against the real Context Runtime and the app's
own backend (agentic_os/knowledge/confirmations.py ``LocalConfirmationBackend``) through every consumer.

A scripted local model (tests/_scripted_proposer.py: Context Runtime's own ``LocalModelProposer`` over a fake endpoint) proposes that
the amendment sets the Monthly Fee. Context Runtime withholds the figure and offers a card (``confirm.Shown``). A person decides through the
app: the app issues the decision (approvals-layer signature, audit receipt, digit-free approval reference) and hands it to Context Runtime's
confirmation API, which decides what it activates. Every consumer then re-verifies the person's record at use.
"""
from __future__ import annotations

import json
import os
import threading
import time

import pytest

from tests._desktop_world import DesktopWorld

pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")

from tests._scripted_proposer import proposer, set_value  # noqa: E402

PA, PB = "Alder Systems Ltd", "Brook Logistics Inc"
MSA = (f"MASTER SERVICES AGREEMENT between {PA} (\"Supplier\") and {PB} (\"Customer\"), made on 2022-01-10.\n\n"
       "3.1 MONTHLY FEE: Customer shall pay Supplier a Monthly Fee of USD 13,600 each month.\n\n"
       "7.1 LATE FEE: A Late Fee of USD 100 applies to each late invoice.\n")
RECITAL = "WHEREAS the parties are bound by the Master Services Agreement made on 2022-01-10 and now agree as follows."
SENTENCE = "The Monthly Fees are USD 15,000."


def am(*body: str, dated: str = "2022-06-01", applies: str = "apply from the date of signature") -> str:
    paras = [f"AMENDMENT NO. 1 between {PA} and {PB}, dated {dated}; the changes below {applies}.", RECITAL]
    return "\n\n".join(paras + [f"{k}. {s}" for k, s in enumerate(body, 1)])


Q = "What Monthly Fee applies?"


@pytest.fixture
def w(tmp_path, monkeypatch):
    """The installed app with its confirmation backend and a registered folder whose amendment a model reads."""
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "PROPOSER", proposer(set_value("monthly fee", "USD 15,000")))
    facts.forget_readers()
    world = DesktopWorld(tmp_path, monkeypatch, apps=True)
    world.dir = world.folder("contracts", {"msa.txt": MSA, "a1.txt": am(SENTENCE)})
    world.register(world.dir)
    rec = fact(world)
    world.slot = rec["fact_ref"]
    world.cand = rec["confirmation"]["proposed"][0]["ref"]
    yield world
    facts.forget_readers()


def ask(w):
    r = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q})
    assert r.status_code == 200, r.text[:300]
    return r.json()


def fact(w, reply=None):
    reply = reply or ask(w)
    return next(f for f in reply["contract_facts"]["facts"] if f["slot_ref"].endswith("#slot:monthly fee"))


def answered(w):
    """How the screen names the answer a card is for: the verdict of the fact in the reply it came from (reply.verdict)."""
    v = ((ask(w).get("verdict") or {}).get("facts") or {}).get(w.slot) or {}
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
    """The same question through Sidekick (closest passages) and a connected agent's knowledge.search: each one's record of the figure."""
    agent = w.connect_agent(["projects.read", "knowledge.read"])
    w.allow(agent)
    side = ask(w)
    out = agent.invoke("knowledge.search", query=Q)["output"]
    pick = lambda r: next(f for f in r["contract_facts"]["facts"] if f["slot_ref"] == w.slot)   # noqa: E731
    return {"sidekick": pick(side), "agent": pick(out)}, side, out


def edit(w, name, text):
    """Change a registered document and wait until it is read again (the app withholds it meanwhile)."""
    from agentic_os.knowledge import facts
    p = w.dir / name
    p.write_text(text)
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    end = time.time() + 20
    while time.time() < end:
        r = ask(w)
        if not r.get("contract_facts_withheld"):
            store = next(iter(w.authority.indexer._stores.values()))
            if not store._reindexing.is_set():
                break
        time.sleep(0.05)
    facts.forget_readers()


def confirmed(w):
    assert decide(w).status_code == 200
    recs, _s, _o = consumers(w)
    return recs


# ── before any decision ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_before_a_decision_the_figure_is_withheld_and_the_card_is_context_runtimes(w):
    rec = fact(w)
    assert rec["status"] == "unresolved" and rec["value"] is None and rec["confirmation"]["state"] == "awaiting_confirmation"
    c = card(w)
    assert c.status_code == 200, c.text
    c = c.json()
    assert c["value"] == "USD 15,000" and SENTENCE in c["sentence"] and c["shown"]["binding"] == c["binding"]
    from context_runtime.contracts.confirm import Shown, binding_of
    shown = Shown(**{**c["shown"], "extractor": tuple(c["shown"]["extractor"]),
                     "family_documents": tuple(tuple(x) for x in c["shown"]["family_documents"])})
    assert binding_of(shown) == c["binding"]                                    # Context Runtime's binding, recomputed from the card


# ── issued, recorded, bound, handed over ────────────────────────────────────────────────────────────────────────────────────────
def test_a_confirmation_is_issued_with_its_binding_and_recorded_with_an_approval_reference(w):
    c = card(w).json()
    r = decide(w)
    assert r.status_code == 200, r.text
    rec = r.json()["record"]
    assert rec["binding"] == c["binding"] and rec["person"] == "local-owner" and rec["runtime"] == "handed_over"
    assert rec["approval_ref"].startswith("fact-approval-") and not any(ch.isdigit() for ch in rec["approval_ref"])
    from runtime_contracts.graph.resolved import free_text_problem
    assert free_text_problem(rec["approval_ref"]) == ""
    from agentic_os.mission.approval import fact_approval_receipt
    audit = open(w.authority.audit.path, encoding="utf-8").read()
    assert fact_approval_receipt(rec["approval_ref"]) in audit and "knowledge.fact_decision" in audit
    assert rec["relation"] == c["relation"]


def test_an_accepted_proposal_is_in_force_everywhere_with_the_persons_record(w):
    recs = confirmed(w)
    for x in recs.values():
        assert x["status"] == "in_force" and x["value"] == "USD 15,000" and x["may_present_value_as_current"], x
        assert x["confirmation"]["state"] == "confirmed_by_person"
    assert records(w)[0]["state"] == "active"
    _r, side, _o = consumers(w)
    f = next(f for f in side["resolution"]["context"]["facts"] if f["slot"]["key"] == "monthly fee")
    ctrl = [e for e in f["evidence"] if e["role"] == "controlling"]
    assert len(ctrl) == 1 and ctrl[0]["verification"] == "verified_human"
    conf = ctrl[0]["confirmation"]
    rec = records(w)[0]
    assert conf["person"] == "local-owner" and conf["approval_ref"] == rec["approval_ref"] and conf["binding"] == rec["binding"]


def test_unauthorized_callers_cannot_confirm_or_reject(w):
    from fastapi.testclient import TestClient
    from tests._desktop_world import BASE
    c = card(w).json()
    body = {"slot": w.slot, "candidate": w.cand, "digest": c["digest"], "fact_ref": c["fact_ref"], "resolution_version": c["resolution_version"]}
    anon = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    for decision in ("confirm", "reject"):
        assert anon.post("/api/knowledge/fact-candidate/decision", json={**body, "decision": decision}).status_code in (401, 403)
        agent = w.connect_agent(["projects.read", "knowledge.read"])
        cl = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
        r = cl.post("/api/knowledge/fact-candidate/decision", json={**body, "decision": decision},
                    headers={"Authorization": f"Bearer {agent.token}"})
        assert r.status_code in (401, 403)
        assert decide(w, decision, c["digest"], csrf="wrong").status_code in (401, 403)
    assert records(w) == []


# ── stale, reused, concurrent ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_card_from_before_a_document_changed_cannot_be_submitted(w):
    c = card(w).json()
    edit(w, "a1.txt", am(SENTENCE, "This instrument is signed in two counterparts."))
    r = w.post("/api/knowledge/fact-candidate/decision", {"slot": w.slot, "candidate": w.cand, "decision": "confirm", "digest": c["digest"],
                                                          "fact_ref": c["fact_ref"], "resolution_version": c["resolution_version"]})
    assert r.status_code in (404, 409), r.text
    assert records(w) == []


def test_a_decision_cannot_be_reused_for_another_value(w):
    c = card(w).json()
    r = w.post("/api/knowledge/fact-candidate/decision", {"slot": w.slot, "candidate": w.cand, "decision": "confirm", "digest": "0" * 64,
                                                          "fact_ref": c["fact_ref"], "resolution_version": c["resolution_version"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale"
    assert records(w) == []


def test_concurrent_decisions_the_first_recorded_wins_the_other_is_a_conflict(w):
    c = card(w).json()
    out = []

    def go(decision):
        r = w.post("/api/knowledge/fact-candidate/decision", {"slot": w.slot, "candidate": w.cand, "decision": decision, "digest": c["digest"],
                                                              "fact_ref": c["fact_ref"], "resolution_version": c["resolution_version"]})
        out.append(r.status_code)
    ts = [threading.Thread(target=go, args=(d,)) for d in ("confirm", "reject", "confirm", "reject")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(out)[0] == 200 and out.count(200) == 1 and all(s == 409 for s in out if s != 200), out
    assert len(records(w)) == 1


# ── what a decision does and does not do ────────────────────────────────────────────────────────────────────────────────────────
def test_a_rejection_does_not_make_the_original_figure_current(w):
    assert decide(w, "reject").status_code == 200
    assert records(w)[0]["state"] == "rejected"
    recs, _side, _out = consumers(w)
    for r in recs.values():
        assert r["status"] == "unresolved" and r["value"] is None and r["may_present_value_as_current"] is False


def test_a_confirmation_cannot_override_a_condition(tmp_path, monkeypatch):
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "PROPOSER", proposer(set_value("monthly fee", "USD 15,000")))
    facts.forget_readers()
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    w.dir = w.folder("contracts", {"msa.txt": MSA, "a1.txt": am(SENTENCE, applies="apply from 30 days after the date of the Consent Notice")})
    w.register(w.dir)
    rec = fact(w)
    w.slot, w.cand = rec["fact_ref"], rec["confirmation"]["proposed"][0]["ref"]
    assert decide(w).status_code == 200
    recs, _s, _o = consumers(w)
    for r in recs.values():
        assert r["status"] == "conditional" and r["value"] is None and r["may_present_value_as_current"] is False


def test_a_changed_document_voids_the_confirmation_everywhere(w):
    confirmed(w)
    edit(w, "a1.txt", am(SENTENCE, "This instrument is signed in two counterparts."))
    recs, side, _o = consumers(w)
    for x in recs.values():
        assert x["value"] is None and x["may_present_value_as_current"] is False
    assert "USD 15,000" not in side["text"]
    assert records(w)[0]["state"] == "invalidated"


def test_sidekick_agents_and_records_say_the_same_status_value_and_reasons(w):
    keys = ("status", "value", "may_present_value_as_current", "gaps", "uncertainty", "completeness", "analysis", "candidates", "confirmation")
    for stage in ("before", "after"):
        if stage == "after":
            assert decide(w).status_code == 200
        recs, side, out = consumers(w)
        assert {k: recs["sidekick"][k] for k in keys} == {k: recs["agent"][k] for k in keys}
        assert side["resolution"] == out["resolution"] and side["verdict"] == out["verdict"]


# ── the approvals layer: forged, revoked, replayed, unauthorised ────────────────────────────────────────────────────────────────
def _withheld_everywhere(w, cls):
    recs, side, _out = consumers(w)
    for x in recs.values():
        assert x["value"] is None and x["may_present_value_as_current"] is False, x
        assert cls in x["reasons"], x
    assert "USD 15,000" not in side["text"]
    return recs


def test_a_confirmation_context_runtime_holds_but_this_app_never_issued_is_withheld(w):
    """A decision written straight into Context Runtime's store (not issued and signed here): Context Runtime applies it, the approvals
    check refuses it at use, so no consumer shows the figure."""
    from agentic_os.knowledge import facts
    from context_runtime.contracts.confirm import Shown, decide as cr_decide
    c = card(w).json()
    shown = Shown(**{**c["shown"], "extractor": tuple(c["shown"]["extractor"]),
                     "family_documents": tuple(tuple(x) for x in c["shown"]["family_documents"])})
    cr_decide(facts.CONFIRMATION_STORE, shown, "local-owner", "accept", approval_ref="fact-approval-ghij", signature_ref="forged")
    facts.forget_readers()
    # Context Runtime asks the approvals layer before it applies a stored acceptance (its store's verify_record): it does not apply this
    # one, and even if it did, every consumer would refuse the record at use (confirmation_mismatch)
    recs, side, _out = consumers(w)
    for x in recs.values():
        assert x["value"] is None and x["may_present_value_as_current"] is False, x
        assert x["status"] == "unresolved" or "confirmation_mismatch" in x["reasons"], x
    assert "USD 15,000" not in side["text"]


def test_a_revoked_confirmation_no_longer_holds_anywhere(w):
    confirmed(w)
    rec = records(w)[0]
    backend = w.app.state.fact_confirmations
    conf = _record_of(w)
    backend.revoke(rec["approval_ref"], "local-owner", "2026-12-07T00:00:00Z", "entered by mistake")
    assert backend.verify(conf, w.slot) == "confirmation_revoked"
    _withheld_everywhere(w, "confirmation_mismatch")          # runtime-contracts withholds it: the approvals check refused the record


def _record_of(w):
    _r, side, _o = consumers(w)
    f = next(f for f in side["resolution"]["context"]["facts"] if f["slot"]["key"] == "monthly fee")
    from runtime_contracts.graph.analysis import HumanConfirmation
    return HumanConfirmation.from_dict(next(e for e in f["evidence"] if e["role"] == "controlling")["confirmation"])


def test_the_approvals_check_of_the_record_context_runtime_carries(w):
    import dataclasses
    confirmed(w)
    backend = w.app.state.fact_confirmations
    conf = _record_of(w)
    assert backend.verify(conf, w.slot) == ""
    assert backend.confirmation_verifier()(conf, conf.binding) is True
    assert backend.confirmation_verifier()(conf, "0" * 64) is False
    assert backend.verify(conf, w.slot.replace("monthly fee", "late fee")) == "confirmation_replayed"
    assert backend.verify(dataclasses.replace(conf, person="someone-else"), w.slot) == "confirmation_replayed"
    assert backend.verify(dataclasses.replace(conf, approval_ref="fact-approval-ghij"), w.slot) == "confirmation_mismatch"
    assert backend.verify(dataclasses.replace(conf, signature_ref="forged"), w.slot) == "confirmation_mismatch"
    backend.authorised = lambda person, tenant, family, at: False
    assert backend.verify(conf, w.slot) == "confirmation_unauthorised"
    backend.authorised = None
    backend.tenant = "another-tenant"
    assert backend.verify(conf, w.slot) == "confirmation_mismatch"


def test_from_response_hands_the_approvals_check_to_present(w, monkeypatch):
    from agentic_os.knowledge import decision_adapter
    confirmed(w)
    seen = []
    D, V = decision_adapter._rc()
    real = V.present

    def present(envelope, *, verifier_version=None, verifiers=None, confirmation_verifier=None):
        seen.append(confirmation_verifier)
        return real(envelope, verifier_version=verifier_version, verifiers=verifiers, confirmation_verifier=confirmation_verifier)
    monkeypatch.setattr(V, "present", present)
    consumers(w)
    conf = _record_of(w)
    assert seen and all(callable(cb) for cb in seen) and seen[-1](conf, conf.binding) is True


def test_every_consumer_path_runs_the_shared_validator(w, monkeypatch):
    """The one resolution path validates (runtime-contracts present, via from_response): a response it refuses is never rendered."""
    from agentic_os.knowledge import decision_adapter
    monkeypatch.setattr(decision_adapter, "present",
                        lambda envelope, *a, **kw: decision_adapter.Presented("malformed", {}, envelope))
    recs, side, out = consumers(w)
    assert side["citations"] == [] and out["passages"] == [] and all(x["value"] is None for x in recs.values())


# ── records are drawn on the figure shown NOW ───────────────────────────────────────────────────────────────────────────────────
def test_a_rejection_stays_on_the_same_proposal_when_the_resolution_moves_on(w):
    assert decide(w, "reject").status_code == 200
    decided = records(w)[0]["decided_at_resolution_version"]
    # the same documents asked about another date: another resolution of the same fact, the same proposal
    rec = w.get("/api/knowledge/fact-confirmations", params={"slot": w.slot, "as_of": "2023-01-01"}).json()["records"][0]
    assert rec["state"] == "rejected" and rec["fact_ref"] == w.slot and rec["decided_at_resolution_version"] == decided
    assert rec["resolution_version"] not in (None, decided)


def test_an_invalidation_is_drawn_on_the_current_figure(w):
    confirmed(w)
    edit(w, "a1.txt", am(SENTENCE, "This instrument is signed in two counterparts."))
    rec = records(w)[0]
    assert rec["state"] == "invalidated" and rec["resolution_version"] == answered(w)["resolution_version"]
    assert rec["decided_at_resolution_version"] != rec["resolution_version"]


# ── versions and positions ──────────────────────────────────────────────────────────────────────────────────────────────────────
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
    point of runtime-contracts' encoder (it reads back and spells the same)."""
    from agentic_os.knowledge import facts
    from context_runtime import contracts as crc
    from runtime_contracts.graph import resolved as RV
    published = crc.VERIFIER_VERSION
    assert isinstance(published, str) and published and not facts.has_digit(published)
    assert RV.digit_free(RV.digit_spelled(published)) == published
    assert facts.verifier_version() == facts.approved_verifier() == published
    assert facts.digit_free("q1 0.6.0") == RV.digit_free("q1 0.6.0") == "qqqb qa.qg.qa"


def test_without_a_published_verifier_version_under_the_final_contract_nothing_is_approved(monkeypatch):
    from agentic_os.knowledge import facts
    from context_runtime import contracts as crc
    from runtime_contracts.graph import resolved as RV
    monkeypatch.delattr(crc, "VERIFIER_VERSION", raising=False)
    assert facts.verifier_version() == "" and facts.approved_verifier() == ""
