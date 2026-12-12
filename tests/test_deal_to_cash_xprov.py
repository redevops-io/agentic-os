"""Cross-provider deal-to-cash (HubSpot + Stripe + accounting): identity, scenarios, parity across accounting backends, swappable slots.

EVERYTHING HERE RUNS ON SYNTHETIC FIXTURES (``agentic_os/integration/xprov_world.py``) and the parity harness's in-memory/fake backends. A green run
shows that the identity layer fails closed and that the existing engines are fed correctly; it is not evidence about HubSpot, Stripe, QuickBooks,
Xero, Business Central or ERPNext as they behave live. The only live-path tests use an injected request function that must never be called.
"""
from __future__ import annotations

import io
import json

import pytest

from agentic_os.integration import accounting_contract as ac
from agentic_os.integration.experiments import deal_to_cash_xprov as X
from agentic_os.integration.xprov_slots import (
    HUBSPOT_ALLOWED_PORTAL_ENV, HUBSPOT_FORBIDDEN_PORTALS_ENV, SlotConfigError, build_slots, check_hubspot_portal, credentials_present, data_use_preview, missing_credentials)
from agentic_os.integration.xprov_world import PAYOUT_ID, SCENARIOS, scenario
from agentic_os.integrations.business.xprov_identity import parse_tags

AVAILABLE, SKIPPED = ac.load_backends()
BACKENDS = [pytest.param(n, id=n) for n in AVAILABLE] + [
    pytest.param(n, id=n, marks=pytest.mark.skip(reason=f"backend not available: {why}")) for n, why in SKIPPED.items()]

# the reference sample, written out independently of the code under test (minor units)
EXPECTED_SAMPLE = {
    ("bank", "debit", 924070, ""), ("processor_fees", "debit", 13890, ""), ("processor_fees", "debit", 11730, ""), ("processor_fees", "debit", 7310, ""),
    ("refund_settlement", "debit", 25000, "SYN-INV-B"), ("dispute_hold", "debit", 18000, "SYN-INV-C"), ("processor_clearing", "credit", 1000000, ""),
}

_OPEN: list = []


def _slots(backend: str, name: str = "baseline", world=None):
    w = world or scenario(name)
    s = build_slots(mode="fixture", backend=backend, world=w, env={})
    _OPEN.append(s)
    return s, w


@pytest.fixture(autouse=True)
def _release():
    yield
    while _OPEN:
        _OPEN.pop().close()


@pytest.fixture(params=BACKENDS)
def backend(request):
    return request.param


def _run(backend: str, name: str, *, approver: str = "alex"):
    s, w = _slots(backend, name)
    res = X.run_mission(s, today=w.today, approver=approver)
    return s, w, res


def _ledger(s) -> list:
    return sorted((l.role, l.side, l.amount, l.invoice_ref) for l in s.accounting.handle.ledger_lines(PAYOUT_ID))


# ═══ identity: explicit references only ═════════════════════════════════════════════════════════════════
def test_tags_are_read_from_metadata_and_memo_text_and_nothing_else():
    assert parse_tags({"redevops:deal": "501", "redevops_line": "L1|L2", "note": "redevops:deal=999"}).as_dict() == {"deal": ["501"], "line": ["L1", "L2"]}
    assert parse_tags("INV memo redevops:deal=501; redevops:invoice=SYN-INV-A;").as_dict() == {"deal": ["501"], "invoice": ["SYN-INV-A"]}
    assert parse_tags("see HS-DEAL-77 and hubspot:deal:78").as_dict() == {"deal": ["77", "78"]}          # the Mission's existing legacy forms
    assert parse_tags("amount 4200.00 USD, customer Acme, deal 501").as_dict() == {}                      # prose and amounts are never a reference
    assert parse_tags({"redevops:deal": "5 01; drop table"}).malformed                                    # malformed is recorded, not repaired
    assert parse_tags(None, "", {}).as_dict() == {}


# ═══ the baseline: the reference numbers through the real engines ═══════════════════════════════════════════
def test_baseline_posts_the_deck_entry_once_and_reads_it_back(backend):
    s, w, res = _run(backend, "baseline")
    r, o = res.report, res.outcome
    assert [x["mode"] for x in r.slots] == ["fixture"] * 3 and all(x["level"] == "FIXTURE" for x in r.slots)
    assert r.clearing.payout_amount == r.clearing.bank_deposit == 924070 and not r.clearing.blocked
    assert {(l.role, l.side, l.amount, l.invoice_ref) for l in r.clearing.entry.lines} == EXPECTED_SAMPLE
    assert o.status == X.EXECUTED_VERIFIED and o.done and o.write_calls == 1
    assert o.receipt.status == "SUCCEEDED" and o.receipt.capability == "accounting.journal.create" and o.verification.value == "verified"
    assert o.integration_receipt.satisfied and o.integration_receipt.observed_state["journal_entry"]["balanced"] is True
    assert s.accounting.handle.entry_count(PAYOUT_ID) == 1 and set(_ledger(s)) == EXPECTED_SAMPLE
    # the refund and the dispute reduce what the customers netted; no blocking exception, only what the books explain
    assert r.codes() == ("DISPUTE_OPEN", "REFUNDED") and not any(e.blocking for e in r.exceptions())
    assert (r.verdict("501").net_received_cents, r.verdict("502").net_received_cents, r.verdict("503").net_received_cents) == (420000, 330000, 225000)
    assert r.verdict("503").disputed_cents == 18000
    # refund settlement brings invoice B from -250.00 to 0.00; invoice C (disputed) is untouched and stays paid
    assert (s.accounting.handle.invoice_outstanding("SYN-INV-B"), s.accounting.handle.invoice_outstanding("SYN-INV-C")) == (0, 0)
    # the invoice links were derived from explicit refs, not from the fixture: the refund and dispute are settled against exactly these
    assert r.resolution.invoice_refs() == {"ch_synth_A": "SYN-INV-A", "ch_synth_B": "SYN-INV-B", "ch_synth_C": "SYN-INV-C",
                                           "re_synth_B": "SYN-INV-B", "dp_synth_C": "SYN-INV-C"}
    # the existing deal engine ran on the linked invoices: all three are paid; HubSpot is told so (a proposal; execution is the existing executor's)
    assert {v.category for v in r.verdicts} == {"PAID_DEAL_NOT_UPDATED"}
    assert sorted((p.deal_ref, p.kind) for p in r.proposals) == [("501", "deal_update"), ("502", "deal_update"), ("503", "deal_update")]


def test_the_difference_is_fees_plus_refund_plus_dispute():
    s, w = _slots("reference-ledger")
    c = X.investigate(s, today=w.today).clearing
    gross = sum(l.amount for l in c.entry.lines if l.side == "credit")
    assert gross - c.payout_amount == 75930 == 32930 + 25000 + 18000          # 759.30


# ═══ scenarios: each one fails closed or posts exactly what is explained ═══════════════════════════════
def _status(res):
    return res.outcome.status if res.outcome else None


def test_clean_paid_deal(backend):
    s, w, res = _run(backend, "clean_paid_deal")
    assert res.report.codes() == () and res.report.verdict("501").category == "PAID_DEAL_NOT_UPDATED"
    assert _status(res) == X.EXECUTED_VERIFIED and s.accounting.handle.entry_count(PAYOUT_ID) == 1
    assert res.report.clearing.payout_amount == 420000 - 13890


def test_partially_paid_invoice_is_reported_and_the_payout_still_posts(backend):
    s, w, res = _run(backend, "partially_paid")
    v = res.report.verdict("501")
    assert res.report.codes() == ("PARTIAL_PAYMENT",) and v.outstanding_cents == 220000 and v.paid_cents == 200000
    assert v.category == "BILLED_NOT_DUE" and not v.held
    assert _status(res) == X.EXECUTED_VERIFIED                          # the receivable simply stays open; the payout's clearing is unaffected
    assert [f.desired_status for f in res.report.findings if f.deal_ref == "501"] == ["partially_paid"]      # informational: no write-back proposed
    assert s.accounting.handle.invoice_outstanding("SYN-INV-A") == 220000


def test_overpayment_is_an_exception_and_nothing_is_posted(backend):
    s, w, res = _run(backend, "overpayment")
    assert res.report.codes("501") == ("OVERPAYMENT",)
    assert res.report.clearing.blocked and _status(res) == X.REFUSED_BLOCKED
    assert s.accounting.handle.entry_count(PAYOUT_ID) == 0 and res.outcome.receipt is None
    assert res.report.proposals == ()                                    # no write-back for a held deal


def test_duplicate_accounting_invoices_are_never_resolved_by_picking_one(backend):
    s, w, res = _run(backend, "duplicate_accounting_invoice")
    assert res.report.codes("501") == ("DUPLICATE_ACCOUNTING_INVOICE",)
    exc = next(e for e in res.report.exceptions() if e.code == "DUPLICATE_ACCOUNTING_INVOICE")
    assert exc.subject == ("SYN-INV-A", "SYN-INV-A2") and "none is chosen" in exc.detail
    assert res.report.resolution.invoice_refs() == {} or "ch_synth_A" not in res.report.resolution.invoice_refs()
    assert _status(res) == X.REFUSED_BLOCKED and s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_duplicate_stripe_charges_are_never_resolved_by_picking_one(backend):
    s, w, res = _run(backend, "duplicate_stripe_charge")
    exc = next(e for e in res.report.exceptions() if e.code == "DUPLICATE_CHARGE")
    assert exc.subject == ("ch_synth_A", "ch_synth_A2") and "none is chosen" in exc.detail
    assert _status(res) == X.REFUSED_BLOCKED and s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_mismatched_amounts_name_every_disagreeing_pair(backend):
    s, w, res = _run(backend, "mismatched_amounts")
    d = next(e.detail for e in res.report.exceptions() if e.code == "AMOUNT_MISMATCH")
    assert "deal 430000 != line items 420000" in d and "deal 430000 != invoice 425000" in d
    assert _status(res) == X.REFUSED_BLOCKED and s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_currency_mismatch_blocks_and_amounts_are_not_compared(backend):
    s, w, res = _run(backend, "currency_mismatch")
    assert res.report.codes("501") == ("CURRENCY_MISMATCH",)
    assert _status(res) == X.REFUSED_BLOCKED and s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_missing_stripe_charge_is_flagged_but_does_not_block_other_deals(backend):
    s, w, res = _run(backend, "missing_stripe_charge")
    assert "NO_PROCESSOR_EVIDENCE" in res.report.codes("501") and res.report.verdict("501").category == "PAID_DEAL_NOT_UPDATED"
    assert _status(res) == X.EXECUTED_VERIFIED                           # deal A is not in the payout; B and C are explained
    assert res.report.clearing.payout_amount == 924070 - (420000 - 13890)


def test_missing_accounting_invoice_for_money_received_blocks(backend):
    s, w, res = _run(backend, "missing_accounting_invoice")
    assert res.report.codes("501") == ("MISSING_ACCOUNTING_INVOICE",)
    assert _status(res) == X.REFUSED_BLOCKED and s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_missing_hubspot_deal_leaves_the_charge_an_orphan(backend):
    s, w, res = _run(backend, "missing_hubspot_deal")
    orphans = [e for e in res.report.exceptions() if e.code == "ORPHAN_REF"]
    assert {sub for e in orphans for sub in e.subject} == {"ch_synth_A", "SYN-INV-A"}
    assert _status(res) == X.REFUSED_BLOCKED and s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_a_look_alike_charge_is_surfaced_and_never_linked(backend):
    """Same amount, currency and date window as deal 501, no explicit reference: the candidate is NAMED, the link is not made."""
    s, w, res = _run(backend, "unlinked_charge")
    r = res.report
    exc = next(e for e in r.exceptions() if e.code == "UNLINKED_CHARGE")
    assert "501" in exc.detail and "not linked" in exc.detail
    assert r.resolution.candidates["ch_synth_A"] == ("501",)
    assert r.resolution.link_for("501").charges == () and "ch_synth_A" not in r.resolution.invoice_refs()
    assert _status(res) == X.REFUSED_BLOCKED and s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_explicit_sources_that_disagree_are_a_conflict_not_a_choice(backend):
    s, w, res = _run(backend, "link_conflict")
    exc = next(e for e in res.report.exceptions() if e.code == "LINK_CONFLICT")
    assert set(exc.subject) == {"ch_synth_A", "SYN-INV-B"} and "deal 501" in exc.detail and "deal 502" in exc.detail
    assert _status(res) == X.REFUSED_BLOCKED and s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_a_record_naming_two_deals_links_to_neither(backend):
    s, w, res = _run(backend, "ambiguous_ref")
    assert "AMBIGUOUS_REF" in res.report.codes()
    linked = {c.id for l in res.report.resolution.links for c in l.charges}
    assert "ch_synth_A" not in linked and "ch_synth_A" not in res.report.resolution.invoice_refs()      # it names two deals: it belongs to neither
    assert _status(res) == X.REFUSED_BLOCKED and s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_a_stripe_customer_that_belongs_to_another_company_conflicts(backend):
    s, w, res = _run(backend, "customer_conflict")
    assert res.report.codes("501") == ("CUSTOMER_CONFLICT",)
    assert _status(res) == X.REFUSED_BLOCKED


def test_billing_per_line_item_links_by_line_and_a_duplicate_line_blocks(backend):
    s, w, res = _run(backend, "per_line_billing")
    assert res.report.codes() == () and _status(res) == X.EXECUTED_VERIFIED
    assert res.report.resolution.invoice_refs()["ch_synth_B1"] == "SYN-INV-B1" and res.report.resolution.invoice_refs()["ch_synth_B2"] == "SYN-INV-B2"
    s2, w2, res2 = _run(backend, "per_line_duplicate")
    exc = next(e for e in res2.report.exceptions() if e.code == "DUPLICATE_ACCOUNTING_INVOICE")
    assert exc.subject == ("SYN-INV-B1", "SYN-INV-B1b") and "L502-1" in exc.detail
    assert _status(res2) == X.REFUSED_BLOCKED and s2.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_a_payout_that_does_not_reconcile_posts_nothing(backend):
    s, w, res = _run(backend, "payout_short_deposit")
    assert res.report.clearing.entry is None and "VARIANCE" in res.report.clearing.variance
    assert _status(res) == X.REFUSED_BLOCKED and s.accounting.handle.entry_count(PAYOUT_ID) == 0


# ═══ approval binding and replay ════════════════════════════════════════════════════════════════════════
def test_no_approval_no_write(backend):
    s, w = _slots(backend)
    prop = X.investigate(s, today=w.today).clearing
    j = X.ExecutionJournal()
    for bad in (None, X.Approval(prop.proposal_id, prop.digest, ""), X.Approval(prop.proposal_id, "sha256:other", "alex"),
                X.Approval("xcp_other", prop.digest, "alex")):
        o = X.execute_clearing(s, prop, bad, journal=j, today=w.today)
        assert o.status == X.REFUSED_NO_APPROVAL and o.receipt is None
    assert s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_a_deal_edited_after_approval_voids_the_approval(backend):
    s, w = _slots(backend)
    prop = X.investigate(s, today=w.today).clearing
    ap = X.approve(prop, "alex", "dec-1")
    w.deal("501")["properties"]["amount"] = "4300.00"                    # the CRM record changes after the person approved
    o = X.execute_clearing(s, prop, ap, journal=X.ExecutionJournal(), today=w.today)
    assert o.status == X.REFUSED_STALE_APPROVAL and o.changed == ("501",) and o.write_calls == 0 and o.receipt is None
    assert s.accounting.handle.entry_count(PAYOUT_ID) == 0
    # re-investigation shows the new state (and the amount mismatch); the old approval does not carry over to it
    fresh = X.investigate(s, today=w.today)
    assert "AMOUNT_MISMATCH" in fresh.codes("501") and fresh.clearing.digest != prop.digest


def test_new_evidence_after_approval_voids_the_approval(backend):
    s, w = _slots(backend)
    prop = X.investigate(s, today=w.today).clearing
    ap = X.approve(prop, "alex")
    w.charge("A")["metadata"] = {}                                       # the charge loses its reference
    assert X.execute_clearing(s, prop, ap, journal=X.ExecutionJournal(), today=w.today).status == X.REFUSED_STALE_APPROVAL
    assert s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_replay_after_success_sends_no_second_write(backend):
    s, w = _slots(backend)
    prop = X.investigate(s, today=w.today).clearing
    ap, j = X.approve(prop, "alex"), X.ExecutionJournal()
    first = X.execute_clearing(s, prop, ap, journal=j, today=w.today)
    again = X.execute_clearing(s, prop, ap, journal=j, today=w.today)
    assert first.status == X.EXECUTED_VERIFIED and first.write_calls == 1
    assert again.status == X.DUPLICATE_SUPPRESSED and again.write_calls == 0 and again.done
    assert s.accounting.handle.entry_count(PAYOUT_ID) == 1 and set(_ledger(s)) == EXPECTED_SAMPLE


def test_uncertain_outcome_that_landed_is_confirmed_by_reading_never_by_writing(backend):
    s, w = _slots(backend)
    prop = X.investigate(s, today=w.today).clearing
    ap, j = X.approve(prop, "alex"), X.ExecutionJournal()
    s.accounting.provider.fault = "timeout_after_write"                  # the provider stored the entry; the reply was lost
    first = X.execute_clearing(s, prop, ap, journal=j, today=w.today)
    assert first.status == X.UNCERTAIN_HELD and first.write_calls == 1 and not first.done
    assert j.get(f"xprov-clearing:{prop.digest}")["state"] == X.ExecutionJournal.UNCERTAIN
    replay = X.execute_clearing(s, prop, ap, journal=j, today=w.today)
    assert replay.status == X.REPLAY_VERIFIED and replay.write_calls == 0 and replay.done
    assert s.accounting.provider.write_calls == 1 and s.accounting.handle.entry_count(PAYOUT_ID) == 1
    assert set(_ledger(s)) == EXPECTED_SAMPLE


def test_uncertain_outcome_that_did_not_land_is_held_for_a_person_not_retried(backend):
    s, w = _slots(backend)
    prop = X.investigate(s, today=w.today).clearing
    ap, j = X.approve(prop, "alex"), X.ExecutionJournal()
    s.accounting.provider.fault = "fail_before_write"
    first = X.execute_clearing(s, prop, ap, journal=j, today=w.today)
    assert first.status == X.UNCERTAIN_HELD and s.accounting.handle.entry_count(PAYOUT_ID) == 0
    for _ in range(2):                                                   # replays read the ledger; the entry is absent; still no write
        r = X.execute_clearing(s, prop, ap, journal=j, today=w.today)
        assert r.status == X.UNCERTAIN_HELD and r.write_calls == 0 and "a person must check the ledger" in r.detail
    assert s.accounting.provider.write_calls == 1 and s.accounting.handle.entry_count(PAYOUT_ID) == 0


def test_the_journal_survives_a_restart(tmp_path, backend):
    path = str(tmp_path / "xprov.jsonl")
    s, w = _slots(backend)
    prop = X.investigate(s, today=w.today).clearing
    ap = X.approve(prop, "alex")
    s.accounting.provider.fault = "timeout_after_write"
    X.execute_clearing(s, prop, ap, journal=X.ExecutionJournal(path), today=w.today)
    again = X.execute_clearing(s, prop, ap, journal=X.ExecutionJournal(path), today=w.today)      # a new process, the same file
    assert again.status == X.REPLAY_VERIFIED and again.write_calls == 0


# ═══ parity: identical results for every accounting backend ═════════════════════════════════════════════
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_backend_gives_the_reference_ledgers_result(name):
    sigs = {}
    for b in AVAILABLE:
        s, w, res = _run(b, name)
        led = sorted((l.role, l.side, l.amount, l.invoice_ref) for l in s.accounting.handle.ledger_lines(PAYOUT_ID))
        sigs[b] = X.signature(res.report, res.outcome, led)
        sigs[b]["entries"] = s.accounting.handle.entry_count(PAYOUT_ID)
    ref = sigs.pop("reference-ledger")
    assert sigs, "no backend besides the reference ledger was available"
    for b, sig in sigs.items():
        assert sig == ref, f"{b} differs from the reference ledger on scenario {name}"


# ═══ slots: fixture by default, live only with credentials, gate always ═════════════════════════════════
def test_status_rows_say_fixture_and_what_live_would_rest_on():
    s, w = _slots("quickbooks")
    rows = {r["slot"]: r for r in s.status()}
    assert {r["mode"] for r in rows.values()} == {"fixture"} and {r["level"] for r in rows.values()} == {"FIXTURE"}
    assert rows["hubspot"]["live_capable_level"] == "LIVE-VERIFIED"
    assert rows["stripe"]["live_capable_level"] == "LIVE-CAPABLE" and rows["accounting"]["live_capable_level"] == "LIVE-CAPABLE"
    assert all("not evidence of live behaviour" in r["basis"] for r in rows.values())
    ref, _ = _slots("reference-ledger")
    assert {r["slot"]: r for r in ref.status()}["accounting"]["live_capable_level"] == "FIXTURE"


def test_live_never_falls_back_to_a_fixture_and_names_only_variables():
    with pytest.raises(SlotConfigError) as e:
        build_slots(mode="live", backend="quickbooks", env={"STRIPE_API_KEY": "rk_test_SECRETVALUE-DO-NOT-STORE"})
    msg = str(e.value)
    assert "HUBSPOT_ACCESS_TOKEN" in msg and "SECRETVALUE" not in msg
    assert missing_credentials("quickbooks", {}) and not missing_credentials("stripe", {"STRIPE_API_KEY": "x"})
    assert credentials_present("stripe", {"STRIPE_API_KEY": "x"}) and not credentials_present("erpnext", {"ERPNEXT_URL": "x"})


def test_auto_goes_live_only_where_credentials_exist_and_the_gate_still_decides():
    calls = []
    s = build_slots(mode="auto", backend="reference-ledger", world=scenario("baseline"),
                    env={"STRIPE_API_KEY": "rk_test_x"}, request=lambda *a, **k: calls.append(a) or (200, {}))
    _OPEN.append(s)
    assert s.modes() == {"hubspot": "fixture", "stripe": "live", "accounting": "fixture"}
    assert {r["slot"]: r["level"] for r in s.status()} == {"hubspot": "FIXTURE", "stripe": "LIVE-CAPABLE", "accounting": "FIXTURE"}
    res = X.run_mission(s, today="2026-03-12")
    assert res.report is None and res.refused.startswith("REFUSED_DATA_USE")      # the gate refused before the provider was ever called
    assert calls == []
    # even when the operator attests the connection, Stripe stays denied (metering and agent registration are UNKNOWN in the registry)
    s2 = build_slots(mode="auto", backend="reference-ledger", world=scenario("baseline"), env={"STRIPE_API_KEY": "rk_test_x"},
                     customer_authorised=True, request=lambda *a, **k: calls.append(a) or (200, {}))
    _OPEN.append(s2)
    assert X.run_mission(s2, today="2026-03-12").refused.startswith("REFUSED_DATA_USE") and calls == []


def test_the_fixture_run_shows_what_the_gate_would_say_about_live():
    s, w = _slots("quickbooks")
    prev = {(r["provider"], r["capability"]): r for r in X.investigate(s, today=w.today).data_use_preview}
    assert not prev[("stripe", "billing.charge.read")]["allowed"]           # registered OPT_IN, but denied like every Stripe read (metering UNKNOWN)
    assert not prev[("quickbooks", "accounting.journal.create")]["allowed"]  # agent registration UNKNOWN
    assert prev[("hubspot", "crm.deal.read")]["allowed"] is False           # without an attested authorised connection
    assert data_use_preview(s, customer_authorised=True)                     # callable directly


# Synthetic portal ids supplied through configuration: the code under test has no baked-in portal.
_PORTAL_ENV = {HUBSPOT_ALLOWED_PORTAL_ENV: "1111111", HUBSPOT_FORBIDDEN_PORTALS_ENV: "2222222, 3333333"}


def test_hubspot_portal_check_allows_only_the_configured_developer_test_account():
    ok = lambda *a, **k: (200, {"portalId": 1111111, "accountType": "DEVELOPER_TEST"})          # noqa: E731
    assert check_hubspot_portal("t", request=ok, env=_PORTAL_ENV) == {"portal_id": "1111111", "account_type": "DEVELOPER_TEST"}
    for body in ({"portalId": 2222222, "accountType": "STANDARD"},              # a forbidden portal
                 {"portalId": 3333333, "accountType": "DEVELOPER_TEST"},        # forbidden even with the right type
                 {"portalId": 1111111, "accountType": "STANDARD"},              # allowed portal, wrong account type
                 {"portalId": 4444444, "accountType": "DEVELOPER_TEST"},        # some other portal
                 {}):
        with pytest.raises(SlotConfigError) as e:
            check_hubspot_portal("TOKENVALUE", request=lambda *a, **k: (200, body), env=_PORTAL_ENV)
        assert "TOKENVALUE" not in str(e.value) and "no data call was made" in str(e.value)
    with pytest.raises(SlotConfigError):
        check_hubspot_portal("t", request=lambda *a, **k: (401, {}), env=_PORTAL_ENV)


def test_hubspot_portal_check_forbidden_list_wins_over_the_allowed_portal():
    env = {HUBSPOT_ALLOWED_PORTAL_ENV: "1111111", HUBSPOT_FORBIDDEN_PORTALS_ENV: "1111111"}
    with pytest.raises(SlotConfigError):
        check_hubspot_portal("t", request=lambda *a, **k: (200, {"portalId": 1111111, "accountType": "DEVELOPER_TEST"}), env=env)


def test_hubspot_portal_check_refuses_when_the_allowed_portal_is_not_configured():
    calls = []
    def req(*a, **k):
        calls.append(a)
        return 200, {"portalId": 1111111, "accountType": "DEVELOPER_TEST"}
    for env in ({}, {HUBSPOT_ALLOWED_PORTAL_ENV: "  "}, {HUBSPOT_FORBIDDEN_PORTALS_ENV: "2222222"}):
        with pytest.raises(SlotConfigError) as e:
            check_hubspot_portal("t", request=req, env=env)
        assert HUBSPOT_ALLOWED_PORTAL_ENV in str(e.value) and "no data call was made" in str(e.value)
    assert calls == []                  # refused before any call was made


# ═══ the runner ═════════════════════════════════════════════════════════════════════════════════════════
def test_cli_fixture_dry_run_and_approved_run():
    buf = io.StringIO()
    assert X.main(["--fixture", "--backend", "xero", "--scenario", "baseline", "--json"], out=buf) == 0
    d = json.loads(buf.getvalue())
    assert d["clearing"]["blocked"] is False and "execution" not in d and all(s["mode"] == "fixture" for s in d["slots"])
    buf2 = io.StringIO()
    assert X.main(["--fixture", "--backend", "xero", "--approver", "alex", "--json"], out=buf2) == 0
    assert json.loads(buf2.getvalue())["execution"]["status"] == "EXECUTED_VERIFIED"
    buf3 = io.StringIO()
    assert X.main(["--fixture", "--scenario", "overpayment", "--approver", "alex", "--json"], out=buf3) == 1
    assert json.loads(buf3.getvalue())["execution"]["status"] == "REFUSED_BLOCKED"


def test_cli_live_without_credentials_exits_2_and_a_live_report_has_no_content(capsys):
    assert X.main(["--live", "--backend", "quickbooks"], env={}) == 2
    err = capsys.readouterr().err
    assert "HUBSPOT_ACCESS_TOKEN" in err and "STRIPE_API_KEY" in err
    s, w = _slots("reference-ledger")
    red = X.investigate(s, today=w.today).to_dict(redact=True)
    blob = json.dumps(red)
    assert red["deals"] == 3 and "501" not in blob and "RDO-DEMO" not in blob and "420000" not in blob


def test_docs_name_every_scenario_and_slot():
    from pathlib import Path
    page = (Path(__file__).resolve().parents[1] / "docs" / "connectors" / "deal-to-cash-cross-provider.md").read_text()
    for name in SCENARIOS:
        assert name in page, name
    for slot in ("FIXTURE", "LIVE-CAPABLE", "LIVE-VERIFIED", "HubSpot", "Stripe", "QuickBooks", "Xero", "Business Central", "ERPNext", "reference ledger"):
        assert slot in page, slot
    assert "not evidence" in page
