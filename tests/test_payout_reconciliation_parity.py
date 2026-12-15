"""Accounting-backend parity: the SAME ``run_payout_reconciliation`` core and the SAME assertions against every
registered accounting backend (ERPNext, QuickBooks Online, ...), plus the reference ledger that specifies the
contract (agentic_os/integration/accounting_contract.py).

A backend plugs in by exposing ``parity_backend() -> BackendHarness`` in a module listed in
``accounting_contract.BACKEND_MODULES``. Nothing here is backend-specific; a backend that is not merged yet is
reported as skipped with the reason, never silently omitted. Everything runs on fakes/recorded fixtures with
synthetic data: PASSING THIS SUITE IS NOT LIVE VERIFICATION of any backend.
"""
from __future__ import annotations

import json

import pytest

from agentic_os.integration import ExceptionCategory, ObligationStatus
from agentic_os.integration import accounting_contract as ac
from agentic_os.integration.accounting_fixture import (
    MANIFEST_PATH, PAYOUT_ID, broken_scenario, manifest, manifest_json, sample_scenario,
)
from agentic_os.integration.experiments.payout_reconciliation import run_payout_reconciliation
from agentic_os.integration.testkit import PayoutFixture, seed_providers, synthetic_payout
from agentic_os.integration.accounting_fixture import AccountingScenario

AVAILABLE, SKIPPED = ac.load_backends()
BACKENDS = [pytest.param(n, id=n) for n in AVAILABLE] + [
    pytest.param(n, id=n, marks=pytest.mark.skip(reason=f"backend not available: {why}")) for n, why in SKIPPED.items()]

# What the sample MUST post, written out independently of build_clearing_entry (minor units).
EXPECTED_SAMPLE = {
    ("bank", "debit", 924070, ""), ("processor_fees", "debit", 13890, ""), ("processor_fees", "debit", 11730, ""),
    ("processor_fees", "debit", 7310, ""), ("refund_settlement", "debit", 25000, "SYN-INV-B"),
    ("dispute_hold", "debit", 18000, "SYN-INV-C"), ("processor_clearing", "credit", 1000000, ""),
}


_OPEN: list = []


def _make(name: str):
    b = AVAILABLE[name].make()
    _OPEN.append(b)
    return b


@pytest.fixture(autouse=True)
def _release_backends():
    yield
    while _OPEN:
        _OPEN.pop().close()


def _key(ln) -> tuple:
    return (ln.role, ln.side, ln.amount, ln.invoice_ref)


def _generic_scenario() -> AccountingScenario:
    fx = synthetic_payout(seed=1, charges=3, with_refund=False, with_dispute=True)
    return AccountingScenario(name="generic_synthetic", payout=fx, payout_date="2026-03-10")


def _run(name: str, sc: AccountingScenario):
    b = _make(name)
    b.seed(sc)
    stripe, _bank, _acct = seed_providers(sc.payout)
    # the accounting backend serves the bank-deposit read too (the deposit as the books see it)
    out = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    return b, stripe, out


@pytest.fixture(params=BACKENDS)
def backend(request):
    return request.param


# ── the contract objects every backend must serve ───────────────────────────────────────────────────────
def test_backend_serves_invoices_payments_and_deposits_in_exact_minor_units(backend):
    sc = sample_scenario()
    b = _make(backend)
    b.seed(sc)
    invs = [b.accounting.read_object("invoice", i.ref).normalized_fields for i in sc.invoices]
    assert [f["amount"] for f in invs] == [420000, 355000, 225000] and sum(f["amount"] for f in invs) == 1000000
    assert all(type(f["amount"]) is int and type(f["outstanding"]) is int for f in invs)   # never float
    # receipts applied; the credit note raised for the refund leaves invoice B holding a customer credit
    assert [f["outstanding"] for f in invs] == [0, -25000, 0]
    assert b.accounting.read_object("invoice", "SYN-INV-NOPE") is None
    pay = b.accounting.search_objects("payment", {"invoice_ref": "SYN-INV-B"})
    assert [p.normalized_fields["amount"] for p in pay] == [355000]
    dep = b.accounting.search_objects("deposit", {"payout_ref": PAYOUT_ID})
    assert [d.normalized_fields["amount"] for d in dep] == [924070]
    assert b.entry_count(PAYOUT_ID) == 0


# ── the happy path: identical core, identical assertions ────────────────────────────────────────────────
def test_sample_payout_reconciles_posts_one_balanced_entry_and_reads_it_back(backend):
    sc = sample_scenario()
    b, _stripe, out = _run(backend, sc)
    assert out.reconciliation.reconciled and out.ok and out.exception is None
    assert out.discharge.obligation.status == ObligationStatus.SATISFIED
    assert out.reconciliation.payout_amount == out.reconciliation.bank_deposit == 924070
    assert out.reconciliation.computed_amount == 924070 and out.reconciliation.component_variance == 0
    # the receipt holds what was OBSERVED in the books
    je = out.discharge.receipt.observed_state["journal_entry"]
    assert je["payout"] == PAYOUT_ID and je["amount"] == 924070 and je["balanced"] is True and je["posted"] is True
    assert je["total_debit"] == je["total_credit"] == 1000000
    assert {(l["role"], l["side"], l["amount"], l["invoice_ref"]) for l in je["lines"]} == EXPECTED_SAMPLE
    # independent of the provider: the backend's STORE holds exactly that entry, once
    assert b.entry_count(PAYOUT_ID) == 1
    assert {_key(l) for l in b.ledger_lines(PAYOUT_ID)} == EXPECTED_SAMPLE
    assert sum(l.amount for l in b.ledger_lines(PAYOUT_ID) if l.side == "debit") == \
        sum(l.amount for l in b.ledger_lines(PAYOUT_ID) if l.side == "credit") == 1000000
    # R1: it is exactly the entry the contract describes
    want = ac.build_clearing_entry(out.discharge.receipt.observed_state["journal_entry"] | {
        "components": [{"id": t.id, "type": t.type, "amount": t.amount, "invoice_ref": t.invoice_ref}
                       for t in sc.payout.txns]})
    assert {_key(l) for l in want.lines} == EXPECTED_SAMPLE


def test_dispute_hold_is_an_open_item_not_a_write_off_and_invoice_c_stays_paid(backend):
    sc = sample_scenario()
    b, _s, out = _run(backend, sc)
    je = out.discharge.receipt.observed_state["journal_entry"]
    assert je["open_items"] == [{"kind": "dispute_hold", "amount": 18000, "invoice_ref": "SYN-INV-C",
                                 "source_id": f"txn_{PAYOUT_ID}_dp_C", "status": "open"}]
    # the dispute neither reopens nor writes off invoice C; the refund settlement clears B's credit to exactly 0;
    # no invoice is left owing (R3b)
    assert b.invoice_outstanding("SYN-INV-C") == 0 and b.invoice_outstanding("SYN-INV-B") == 0
    assert b.invoice_outstanding("SYN-INV-A") == 0
    inv_c = b.accounting.read_object("invoice", "SYN-INV-C").normalized_fields
    assert inv_c["outstanding"] == 0 and inv_c["status"].lower() == "paid"
    assert not any(l.role in ("other",) for l in b.ledger_lines(PAYOUT_ID))


def test_no_revenue_or_refund_expense_is_recognised_by_the_payout_entry(backend):
    b, _s, _o = _run(backend, sample_scenario())
    roles = {l.role for l in b.ledger_lines(PAYOUT_ID)}
    assert roles <= set(ac.ROLES)
    assert b.pnl_roles(PAYOUT_ID) <= {ac.PROCESSOR_FEES}       # fees are the only P&L the entry touches
    # fees recognised once: one fee line per charge, summing to 329.30
    assert sum(l.amount for l in b.ledger_lines(PAYOUT_ID) if l.role == ac.PROCESSOR_FEES) == 32930


def test_rerun_is_idempotent_and_posts_once(backend):
    sc = sample_scenario()
    b = _make(backend)
    b.seed(sc)
    stripe, _bank, _acct = seed_providers(sc.payout)
    first = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    again = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    assert first.ok and again.ok
    assert b.entry_count(PAYOUT_ID) == 1
    assert {_key(l) for l in b.ledger_lines(PAYOUT_ID)} == EXPECTED_SAMPLE      # nothing doubled
    assert first.discharge.receipt.observed_state == again.discharge.receipt.observed_state


def test_generic_synthetic_payout_with_adjustment_posts_what_the_contract_describes(backend):
    sc = _generic_scenario()
    b, _s, out = _run(backend, sc)
    assert out.ok
    comps = [{"id": t.id, "type": t.type, "amount": t.amount, "invoice_ref": t.invoice_ref} for t in sc.payout.txns]
    want = ac.build_clearing_entry({"id": f"je_{sc.payout_id}", "payout": sc.payout_id, "currency": sc.currency,
                                    "amount": sc.payout.net_amount, "components": comps})
    assert sorted(_key(l) for l in b.ledger_lines(sc.payout_id)) == sorted(_key(l) for l in want.lines)
    assert out.discharge.receipt.observed_state["journal_entry"]["balanced"] is True


def test_refund_without_an_invoice_link_is_refused_and_nothing_is_posted(backend):
    fx = synthetic_payout(seed=2, charges=2, with_refund=True)          # the refund names no invoice
    sc = AccountingScenario(name="unlinked_refund", payout=fx, payout_date="2026-03-10")
    b, _s, out = _run(backend, sc)
    assert out.reconciliation.reconciled and not out.ok
    assert out.discharge.exception.category == ExceptionCategory.ACTION_FAILED
    assert b.entry_count(sc.payout_id) == 0 and b.ledger_lines(sc.payout_id) == []


# ── R7: a payout that does not reconcile posts nothing ──────────────────────────────────────────────────
@pytest.mark.parametrize("mode", ["missing_fee", "deposit_short", "unknown_type"])
def test_unreconciled_payout_posts_nothing_and_raises_a_variance_exception(backend, mode):
    sc = broken_scenario(mode)
    b = _make(backend)
    b.seed(sc)
    stripe, _bank, _acct = seed_providers(sc.payout)
    out = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    assert not out.reconciliation.reconciled and not out.ok
    assert out.exception.category == ExceptionCategory.RECONCILIATION_VARIANCE
    assert b.entry_count(PAYOUT_ID) == 0 and b.ledger_lines(PAYOUT_ID) == []


# ── backend-neutral contract + fixture unit tests (run once, no backend) ────────────────────────────────
def test_sample_numbers_match_the_reference_sample():
    m = manifest()["totals"]
    assert (m["invoices"], m["processor_fees"], m["refunds"], m["dispute_holds"], m["net_payout"],
            m["bank_deposit"], m["difference"]) == ("10000.00", "329.30", "250.00", "180.00", "9240.70",
                                                    "9240.70", "759.30")


def test_manifest_is_deterministic_and_matches_the_committed_file():
    assert manifest_json() == manifest_json()
    assert MANIFEST_PATH.read_text() == manifest_json(), "run: python -m agentic_os.integration.accounting_fixture --write"
    assert json.loads(MANIFEST_PATH.read_text())["sha256"] == manifest()["sha256"]


def test_money_conversion_is_exact_and_refuses_lost_precision():
    assert ac.to_minor("9240.70") == 924070 and ac.to_minor(9240.7) == 924070 and ac.to_minor("0.1") == 10
    assert ac.to_minor("1000") == 100000 and ac.to_minor("5", "jpy") == 5
    for bad in ("1.005", "abc", None, True, "NaN", "Infinity"):
        with pytest.raises(ValueError):
            ac.to_minor(bad)
    assert ac.decimal_str(924070) == "9240.70" and ac.decimal_str(5, "jpy") == "5"


def test_clearing_entry_balances_and_refuses_unbalanced_or_unknown_input():
    sc = sample_scenario()
    comps = [{"id": t.id, "type": t.type, "amount": t.amount, "invoice_ref": t.invoice_ref} for t in sc.payout.txns]
    e = ac.build_clearing_entry({"payout": PAYOUT_ID, "currency": "usd", "amount": 924070, "components": comps})
    assert e.total_debit == e.total_credit == 1000000 and e.bank_amount == 924070
    with pytest.raises(ValueError, match="balance"):
        ac.build_clearing_entry({"payout": PAYOUT_ID, "amount": 924071, "components": comps})
    with pytest.raises(ValueError, match="unknown component"):
        ac.build_clearing_entry({"payout": PAYOUT_ID, "amount": 1, "components": [
            {"id": "x", "type": "mystery", "amount": 1}]})
    with pytest.raises(ValueError, match="integer minor"):
        ac.build_clearing_entry({"payout": PAYOUT_ID, "amount": 1, "components": [
            {"id": "x", "type": "charge", "amount": 1.0}]})
    # totals-only payload (no components) is still accepted, without invoice linkage
    t = ac.build_clearing_entry({"payout": PAYOUT_ID, "amount": 9000, "lines": {"charge": 10000, "fee": 1000}})
    assert t.total_debit == t.total_credit == 10000


def test_read_back_computes_balance_from_the_lines_not_from_the_request():
    L = ac.LedgerLine
    ok = ac.journal_observation_fields("je", "po", "usd", [L("bank", "debit", 5), L("processor_clearing", "credit", 5)])
    assert ok["balanced"] is True and ok["amount"] == 5
    bad = ac.journal_observation_fields("je", "po", "usd", [L("bank", "debit", 5), L("processor_clearing", "credit", 4)])
    assert bad["balanced"] is False                     # a backend that drops/garbles a line fails verification
    draft = ac.journal_observation_fields("je", "po", "usd", [L("bank", "debit", 5), L("processor_clearing", "credit", 5)],
                                          posted=False)
    assert draft["balanced"] is False                   # a draft is not a posted entry
