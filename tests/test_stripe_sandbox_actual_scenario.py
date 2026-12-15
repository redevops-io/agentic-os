"""The "stripe-sandbox actual" scenario: the engine, every accounting backend, the Excel working paper, the QuickBooks sandbox
seeding tool and the demo entry point, all on SYNTHETIC ids that mirror the structure and figures of the owner's Stripe test
sandbox (gross 10,000.00; card fees 291.20; dispute fee 15.00; refund 250.00; dispute 180.00; expected payout 9,263.80;
discrepancy 736.20).

This is a SECOND scenario. The older fixture in ``agentic_os/integration/accounting_fixture.py`` (329.30 / 9,240.70 / 759.30) is the
engine unit-test fixture and is exercised by ``test_payout_reconciliation_parity.py``; it is not touched here.

Everything is offline and fixture-grade. PASSING THIS SUITE IS NOT LIVE VERIFICATION of Stripe, QuickBooks, Excel or any backend.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from agentic_os.integration import ExceptionCategory, ObligationStatus
from agentic_os.integration import accounting_contract as ac
from agentic_os.integration import stripe_sandbox_actual as sbx
from agentic_os.integration.experiments import payout_reconciliation_demo as demo
from agentic_os.integration.experiments.payout_reconciliation import run_payout_reconciliation
from agentic_os.integration.providers import quickbooks_core as qc
from agentic_os.integration.providers import quickbooks_seed as qs
from agentic_os.integration.providers.quickbooks_fake import FakeQuickBooks, parity_accounts, parity_store_views
from agentic_os.integration.providers.stripe_payouts import StripePayoutsProvider
from agentic_os.integration.testkit import seed_providers

AVAILABLE, SKIPPED = ac.load_backends()
BACKENDS = [pytest.param(n, id=n) for n in AVAILABLE]

# what the scenario MUST post, written out independently of build_clearing_entry (minor units)
EXPECTED = {
    ("bank", "debit", 926380, ""),
    ("processor_fees", "debit", 12210, ""), ("processor_fees", "debit", 10325, ""),
    ("processor_fees", "debit", 6033, ""), ("processor_fees", "debit", 552, ""),
    ("processor_fees", "debit", 1500, "SYN-INV-C"),                    # the dispute fee follows the disputed invoice
    ("refund_settlement", "debit", 25000, "SYN-INV-B"),
    ("dispute_hold", "debit", 18000, "SYN-INV-C"),
    ("processor_clearing", "credit", 1000000, ""),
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


def _real_stripe(**kw) -> StripePayoutsProvider:
    """The REAL Stripe provider over the synthetic, GET-only payload (charge+fee lines, refund, dispute + dispute fee)."""
    return StripePayoutsProvider("rk_test_FIXTURE_SYNTHETIC_KEY", request=sbx.fixture_stripe_request(), sleep=lambda s: None,
                                 invoice_refs=sbx.invoice_refs(), **kw)


# ── the figures ─────────────────────────────────────────────────────────────────────────────────────────
def test_the_actual_figures_and_their_arithmetic():
    f = sbx.figures()
    assert (f["gross"], f["card_fees"], f["dispute_fee"], f["refund"], f["dispute"]) == \
        ("10000.00", "291.20", "15.00", "250.00", "180.00")
    assert (f["expected_net_payout"], f["discrepancy"]) == ("9263.80", "736.20")
    assert sbx.EXPECTED_NET == 926380 == sbx.GROSS - sbx.CARD_FEES - sbx.DISPUTE_FEE - 25000 - 18000
    assert sbx.DISCREPANCY == 73620 == 29120 + 1500 + 25000 + 18000
    assert [p[3] for p in sbx.PAYMENTS] == [12210, 10325, 6033, 552] and sum(p[3] for p in sbx.PAYMENTS) == 29120
    # each card fee is 2.9% + 0.30, rounded half up (the pricing the sandbox applied)
    assert all((p[2] * 29 + 500) // 1000 + 30 == p[3] for p in sbx.PAYMENTS)
    assert sum(a for _r, a in sbx.INVOICES) == sbx.GROSS and dict(sbx.INVOICES)["SYN-INV-C"] == 207000 + 18000


def test_ids_are_synthetic_and_the_old_fixture_is_untouched():
    payout, txns = sbx.raw_stripe_payload()
    ids = [payout["id"]] + [t["id"] for t in txns] + [t["source"] for t in txns]
    assert all("SBXSYNTH" in i for i in ids), ids
    assert sbx.PAYOUT_ID.startswith("po_SBXSYNTH")
    from agentic_os.integration.accounting_fixture import manifest
    t = manifest()["totals"]
    assert (t["processor_fees"], t["net_payout"], t["difference"]) == ("329.30", "9240.70", "759.30")


def test_the_scenario_is_derived_from_the_raw_stripe_lines_by_the_real_normaliser():
    sc = sbx.sandbox_actual_scenario()
    by_type: dict = {}
    for t in sc.payout.txns:
        by_type[t.type] = by_type.get(t.type, 0) + t.amount
    assert by_type == {"charge": 1000000, "fee": 30620, "refund": 25000, "dispute": 18000}
    assert sc.payout.net_amount == sc.payout.bank_deposit == 926380
    assert [ (i.ref, i.amount) for i in sc.invoices] == list(sbx.INVOICES)
    assert [(p.id, p.invoice_ref, p.amount) for p in sc.payments if p.invoice_ref == "SYN-INV-C"] == \
        [("pay_synth_C1", "SYN-INV-C", 207000), ("pay_synth_C2", "SYN-INV-C", 18000)]


# ── every accounting backend: same core, same assertions ────────────────────────────────────────────────
@pytest.mark.parametrize("backend", BACKENDS)
def test_engine_finds_the_expected_payout_discrepancy_and_posts_one_balanced_entry(backend):
    sc = sbx.sandbox_actual_scenario()
    b = _make(backend)
    b.seed(sc)
    stripe, _bank, _acct = seed_providers(sc.payout)
    out = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    r = out.reconciliation
    assert r.reconciled and out.ok and out.exception is None
    assert r.payout_amount == r.bank_deposit == r.computed_amount == 926380 and r.component_variance == 0
    assert r.totals["charge"] - r.payout_amount == 73620                   # the total discrepancy, 736.20
    assert r.totals["fee"] + r.totals["refund"] + r.totals["dispute"] == 73620
    assert out.discharge.obligation.status == ObligationStatus.SATISFIED
    je = out.discharge.receipt.observed_state["journal_entry"]
    assert je["balanced"] is True and je["posted"] is True and je["total_debit"] == je["total_credit"] == 1000000
    assert {(l["role"], l["side"], l["amount"], l["invoice_ref"]) for l in je["lines"]} == EXPECTED
    assert b.entry_count(sc.payout_id) == 1 and {_key(l) for l in b.ledger_lines(sc.payout_id)} == EXPECTED
    assert sum(l.amount for l in b.ledger_lines(sc.payout_id) if l.side == "debit") == 1000000


@pytest.mark.parametrize("backend", BACKENDS)
def test_attribution_per_invoice_split_payment_and_open_dispute(backend):
    sc = sbx.sandbox_actual_scenario()
    b = _make(backend)
    b.seed(sc)
    # before: the credit note raised for the refund leaves invoice B holding a customer credit; A and C are paid
    assert [b.invoice_outstanding(r) for r in ("SYN-INV-A", "SYN-INV-B", "SYN-INV-C")] == [0, -25000, 0]
    # invoice C is paid by TWO receipts, 2,070.00 + 180.00, and is paid in full (the dispute does not reopen it)
    pays = b.accounting.search_objects("payment", {"invoice_ref": "SYN-INV-C"})
    assert sorted(p.normalized_fields["amount"] for p in pays) == [18000, 207000]
    assert sum(p.normalized_fields["amount"] for p in pays) == 225000
    assert [p.normalized_fields["amount"] for p in b.accounting.search_objects("payment", {"invoice_ref": "SYN-INV-A"})] == [420000]
    stripe, _b, _a = seed_providers(sc.payout)
    out = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    assert out.ok
    lines = b.ledger_lines(sc.payout_id)
    by_inv: dict = {}
    for l in lines:
        if l.invoice_ref:
            by_inv.setdefault(l.invoice_ref, set()).add((l.role, l.amount))
    assert by_inv == {"SYN-INV-B": {("refund_settlement", 25000)},                       # refund -> B
                      "SYN-INV-C": {("dispute_hold", 18000), ("processor_fees", 1500)}}   # dispute + its fee -> C
    assert [b.invoice_outstanding(r) for r in ("SYN-INV-A", "SYN-INV-B", "SYN-INV-C")] == [0, 0, 0]
    je = out.discharge.receipt.observed_state["journal_entry"]
    assert je["open_items"] == [{"kind": "dispute_hold", "amount": 18000, "invoice_ref": "SYN-INV-C",
                                 "source_id": "txn_SBXSYNTH_DP_C2", "status": "open"}]
    assert b.pnl_roles(sc.payout_id) <= {ac.PROCESSOR_FEES}                              # nothing but fees reaches the P&L
    inv_c = b.accounting.read_object("invoice", "SYN-INV-C").normalized_fields
    assert inv_c["outstanding"] == 0 and inv_c["status"].lower() == "paid"


@pytest.mark.parametrize("backend", BACKENDS)
def test_rerun_is_idempotent(backend):
    sc = sbx.sandbox_actual_scenario()
    b = _make(backend)
    b.seed(sc)
    stripe, _b, _a = seed_providers(sc.payout)
    first = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    again = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    assert first.ok and again.ok and b.entry_count(sc.payout_id) == 1
    assert first.discharge.receipt.observed_state == again.discharge.receipt.observed_state


@pytest.mark.parametrize("mode", ["missing_fee", "deposit_short", "deposit_missing"])
@pytest.mark.parametrize("backend", BACKENDS)
def test_a_payout_that_does_not_tie_posts_nothing(backend, mode):
    """``deposit_missing`` is the state BEFORE a payout is verified: the books hold no deposit, so nothing is booked."""
    sc = sbx.broken_sandbox_scenario(mode)
    b = _make(backend)
    b.seed(sc)
    stripe, _b, _a = seed_providers(sc.payout)
    out = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    assert not out.reconciliation.reconciled and not out.ok
    assert out.exception.category == ExceptionCategory.RECONCILIATION_VARIANCE
    assert b.entry_count(sc.payout_id) == 0 and b.ledger_lines(sc.payout_id) == []


def test_proposed_entries_balance_and_the_contract_entry_is_the_one_quickbooks_plans():
    sc = sbx.sandbox_actual_scenario()
    comps = [{"id": t.id, "type": t.type, "amount": t.amount, "invoice_ref": t.invoice_ref} for t in sc.payout.txns]
    fields = {"payout": sc.payout_id, "currency": "usd", "amount": 926380, "components": comps}
    entry = ac.build_clearing_entry(fields)
    assert entry.total_debit == entry.total_credit == 1000000 and entry.bank_amount == 926380
    assert {_key(l) for l in entry.lines} == EXPECTED
    plan = qc.plan_from_fields(fields, home_currency="usd")
    assert sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in plan.lines) == \
        sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in entry.lines)
    assert sum(l.amount for l in plan.lines if l.side == "debit") == sum(l.amount for l in plan.lines if l.side == "credit")


# ── the REAL Stripe provider over the synthetic payload ─────────────────────────────────────────────────
def test_real_stripe_provider_yields_charge_fee_refund_dispute_and_dispute_fee_lines_with_invoice_links():
    s = _real_stripe()
    f = s.read_object("payout", sbx.PAYOUT_ID).normalized_fields
    assert f["amount"] == 926380 and f["automatic"] is True and len(f["balance_transactions"]) == 11
    lines = {o.normalized_fields["id"]: o.normalized_fields for o in s.search_objects("balance_transaction", {"payout": sbx.PAYOUT_ID})}
    assert (lines["txn_SBXSYNTH_C2"]["type"], lines["txn_SBXSYNTH_C2"]["amount"], lines["txn_SBXSYNTH_C2"]["invoice_ref"]) == ("charge", 18000, "SYN-INV-C")
    assert (lines["txn_SBXSYNTH_C2:fee"]["type"], lines["txn_SBXSYNTH_C2:fee"]["amount"]) == ("fee", 552)
    assert "invoice_ref" not in lines["txn_SBXSYNTH_C2:fee"]                           # a card fee names no invoice
    assert (lines["txn_SBXSYNTH_RE_B"]["type"], lines["txn_SBXSYNTH_RE_B"]["amount"], lines["txn_SBXSYNTH_RE_B"]["invoice_ref"]) == ("refund", 25000, "SYN-INV-B")
    assert (lines["txn_SBXSYNTH_DP_C2"]["type"], lines["txn_SBXSYNTH_DP_C2"]["amount"], lines["txn_SBXSYNTH_DP_C2"]["invoice_ref"]) == ("dispute", 18000, "SYN-INV-C")
    assert (lines["txn_SBXSYNTH_DP_C2:fee"]["type"], lines["txn_SBXSYNTH_DP_C2:fee"]["amount"], lines["txn_SBXSYNTH_DP_C2:fee"]["invoice_ref"]) == ("fee", 1500, "SYN-INV-C")


def test_real_stripe_provider_into_quickbooks_fake_reconciles_and_the_stripe_side_never_writes():
    sc = sbx.sandbox_actual_scenario()
    b = _make("quickbooks")
    b.seed(sc)
    req = sbx.fixture_stripe_request()
    s = StripePayoutsProvider("rk_test_FIXTURE_SYNTHETIC_KEY", request=req, sleep=lambda x: None, invoice_refs=sbx.invoice_refs())
    out = run_payout_reconciliation(s, b.accounting, b.accounting, sbx.PAYOUT_ID)
    assert out.ok and {_key(l) for l in b.ledger_lines(sbx.PAYOUT_ID)} == EXPECTED
    assert req.calls and all(m == "GET" for m, _u in req.calls)


def test_without_the_invoice_link_the_refund_is_refused_not_guessed():
    sc = sbx.sandbox_actual_scenario()
    b = _make("quickbooks")
    b.seed(sc)
    s = StripePayoutsProvider("rk_test_FIXTURE_SYNTHETIC_KEY", request=sbx.fixture_stripe_request(), sleep=lambda x: None)
    out = run_payout_reconciliation(s, b.accounting, b.accounting, sbx.PAYOUT_ID)
    assert not out.ok and out.discharge.exception.category == ExceptionCategory.ACTION_FAILED
    assert b.entry_count(sbx.PAYOUT_ID) == 0


def test_stripe_key_rule_is_unchanged_a_full_secret_key_is_still_refused():
    """Task finding, pinned: the agentic-os Stripe provider refuses ANY ``sk_`` key unless ``allow_secret_key=True``; that refusal is
    intentionally left in place and is NOT narrowed to sk_test_ here."""
    from agentic_os.integration import IntegrationError, IntegrationErrorCode
    for k in ("sk_test_FIXTURE_NOT_A_REAL_KEY", "sk_live_FIXTURE_NOT_A_REAL_KEY"):
        with pytest.raises(IntegrationError) as e:
            StripePayoutsProvider(k, request=sbx.fixture_stripe_request())
        assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED


# ── the narrow, explicit sk_test_ opt-in (default off) ──────────────────────────────────────────────────
def _opt_in_provider(key="sk_test_FIXTURE_NOT_A_REAL_KEY", **kw):
    req = kw.pop("request", None) or sbx.fixture_stripe_request()
    kw.setdefault("allow_test_secret_key", True)
    return StripePayoutsProvider(key, request=req, sleep=lambda s: None, invoice_refs=sbx.invoice_refs(), **kw), req


def test_test_key_opt_in_reads_only_after_balance_says_livemode_false_and_records_a_warning():
    p, req = _opt_in_provider()
    obs = p.read_object("payout", sbx.PAYOUT_ID)
    assert obs is not None
    assert req.calls[0][1].endswith("/v1/balance"), "the livemode proof is the very first call"
    assert all(m == "GET" for m, _ in req.calls)
    assert len(p.warnings) == 1 and "sk_test_" in p.warnings[0] and "livemode=false" in p.warnings[0]
    assert "sk_test_FIXTURE" not in p.warnings[0]
    n = sum(1 for _, u in req.calls if u.endswith("/v1/balance"))
    p.read_object("payout", sbx.PAYOUT_ID)
    assert sum(1 for _, u in req.calls if u.endswith("/v1/balance")) == n, "proved once"


@pytest.mark.parametrize("livemode", [True, None, "false"])
def test_test_key_opt_in_refuses_when_balance_does_not_say_livemode_false_and_makes_no_other_call(livemode):
    from agentic_os.integration import IntegrationError, IntegrationErrorCode
    p, req = _opt_in_provider(request=sbx.fixture_stripe_request(livemode=livemode))
    with pytest.raises(IntegrationError) as e:
        p.read_object("payout", sbx.PAYOUT_ID)
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED and "livemode=false" in str(e.value)
    assert [u.rsplit("/v1/", 1)[1] for _, u in req.calls] == ["balance"], "nothing after the failed proof"
    h = p.health()
    assert h.auth_ok is False, "health() cannot bypass the proof"
    assert [u.rsplit("/v1/", 1)[1] for _, u in req.calls] == ["balance", "balance"], "every later call re-proves first"


@pytest.mark.parametrize("key", ["sk_live_FIXTURE_NOT_A_REAL_KEY", "sk_FIXTURE_WRONG_PREFIX", "sk_testFIXTURE_NO_UNDERSCORE", "rk_live_x_not_sk"])
def test_test_key_opt_in_never_accepts_a_live_or_wrongly_prefixed_secret_key(key):
    from agentic_os.integration import IntegrationError
    req = sbx.fixture_stripe_request()
    if key.startswith("sk_"):
        with pytest.raises(IntegrationError) as e:
            StripePayoutsProvider(key, request=req, allow_test_secret_key=True)
        assert "refusing a full secret key" in str(e.value) and req.calls == []
    else:                                    # the opt-in does not touch the rk_ rule; it never turns an rk_ key into an sk_test_ one
        p = StripePayoutsProvider(key, request=req, allow_test_secret_key=True)
        assert p._needs_test_mode_proof is False


def test_test_key_opt_in_is_off_by_default_and_through_the_live_wiring_only_with_the_named_flag(tmp_path):
    from agentic_os.integration import IntegrationError, IntegrationErrorCode
    with pytest.raises(IntegrationError) as e:
        StripePayoutsProvider("sk_test_FIXTURE_NOT_A_REAL_KEY", request=sbx.fixture_stripe_request())
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED
    from agentic_os.integrations.live import live_reconciliation_providers
    from tests.test_stripe_qbo_live_wiring import ACCOUNTS
    base = {"STRIPE_API_KEY": "sk_test_FIXTURE_NOT_A_REAL_KEY", "QUICKBOOKS_REALM_ID": "9341450000000001", "QUICKBOOKS_CLIENT_ID": "i",
            "QUICKBOOKS_CLIENT_SECRET": "s", "QUICKBOOKS_REFRESH_TOKEN": "r", "QUICKBOOKS_ENVIRONMENT": "sandbox",
            "QUICKBOOKS_TOKEN_STORE_PATH": str(tmp_path / "t.json"), **ACCOUNTS}
    for off in ({}, {"STRIPE_ALLOW_TEST_SECRET_KEY": "0"}, {"STRIPE_ALLOW_TEST_SECRET_KEY": ""}):
        with pytest.raises(IntegrationError):
            live_reconciliation_providers(env={**base, **off}, request=sbx.fixture_stripe_request())
    stripe, _ = live_reconciliation_providers(env={**base, "STRIPE_ALLOW_TEST_SECRET_KEY": "1"}, request=sbx.fixture_stripe_request())
    assert stripe._needs_test_mode_proof is True


def test_demo_live_with_the_opt_in_prints_the_warning_in_evidence_and_receipt(tmp_path):
    fq = FakeQuickBooks()
    parity_store_views(fq, parity_accounts())["seed"](sbx.sandbox_actual_scenario())
    req = _live_router(fq, sbx.fixture_stripe_request())
    env = {**_live_env(fq, tmp_path), "STRIPE_API_KEY": "sk_test_FIXTURE_NOT_A_REAL_KEY", "STRIPE_ALLOW_TEST_SECRET_KEY": "1"}
    plan = demo.run_demo(mode="live", payout_id=sbx.PAYOUT_ID, invoice_refs=sbx.invoice_refs(), env=env, request=req,
                         out=lambda s: None, write_workbook=False)
    r = demo.run_demo(mode="live", payout_id=sbx.PAYOUT_ID, invoice_refs=sbx.invoice_refs(), env=env, request=req, approve=plan.fingerprint,
                      out=lambda s: None, write_workbook=False)
    text = "\n".join(r.transcript)
    assert r.status == "completed" and "WARNING: a full-access Stripe TEST key" in text and "receipt note: WARNING" in text
    assert "sk_test_FIXTURE" not in text
    live_env = {**env, "STRIPE_API_KEY": "sk_live_FIXTURE_NOT_A_REAL_KEY"}
    r2 = demo.run_demo(mode="live", payout_id=sbx.PAYOUT_ID, env=live_env, request=req, out=lambda s: None)
    assert r2.status == "refused" and "refusing a full secret key" in r2.detail


# ── the Excel working paper ─────────────────────────────────────────────────────────────────────────────
def test_excel_working_paper_recomputes_the_actual_figures_and_handles_the_split_payment(tmp_path):
    pytest.importorskip("openpyxl", reason="optional extra: agentic-os[excel]")
    from agentic_os.integration.providers import excel_workbook as xw
    from agentic_os.integration.providers.excel_formula_eval import evaluate_workbook
    from agentic_os.integration.providers.excel_payout_workbook import EC, IR, PR, build_payout_workbook
    from agentic_os.integrations.execution import GovernedEnvelope
    sc = sbx.sandbox_actual_scenario()
    b = _make("reference-ledger")
    b.seed(sc)
    stripe, _b, _a = seed_providers(sc.payout)
    out = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    conn = xw.ExcelWorkbookConnector(tmp_path)
    rep = conn.save_new("actual.xlsx", build_payout_workbook(sc, out),
                        envelope=GovernedEnvelope(intent_hash="h" * 16, capability="sheet.write", provider="excel", tier=2))
    assert rep.ok
    snap = conn.snapshot("actual.xlsx")
    v = evaluate_workbook(xw.formulas_for_evaluator(snap))

    def find(sheet, label):
        return next(val for ref, x in v[sheet].items() if ref.startswith("A") and x == label for val in [v[sheet]["B" + ref[1:]]])
    D = Decimal
    assert find(PR, "Gross charges") == D("10000.00")
    assert find(PR, "Processor fees") == D("306.20")                    # 291.20 card fees + the 15.00 dispute fee
    assert find(PR, "Refunds") == D("250.00") and find(PR, "Dispute holds") == D("180.00")
    assert find(PR, "Computed net payout") == D("9263.80") == find(PR, "Reported payout (input, from processor)")
    assert find(PR, "Difference: gross charges less net payout") == D("736.20")
    assert find(PR, "Tie-out") == "TIED" and find(PR, "Invoices total vs gross charges") == 0
    ir = v[IR]
    assert [ir[f"E{r}"] for r in (5, 6, 7)] == [D("4200.00"), D("3550.00"), D("2250.00")]
    assert ir["G7"] == D("2250.00") and ir["H7"] == 0 and ir["M7"] == "Paid"            # invoice C: two receipts, paid in full
    assert (ir["J6"], ir["K7"]) == (D("250.00"), D("180.00"))                           # refund on B, dispute hold on C
    texts = {c["v"] for c in snap["cells"][IR].values() if c["t"] == "s"}
    assert "pay_synth_C1, pay_synth_C2" in texts
    assert find(EC, "Ready to close") == "READY WITH OPEN ITEMS - REVIEW"


def test_excel_builder_is_unchanged_for_single_receipt_invoices(tmp_path):
    pytest.importorskip("openpyxl", reason="optional extra: agentic-os[excel]")
    from agentic_os.integration.providers.excel_payout_workbook import IR, build_payout_workbook
    ws = build_payout_workbook()[IR]
    assert [ws[f"F{r}"].value for r in (5, 6, 7)] == ["pay_synth_A", "pay_synth_B", "pay_synth_C"]


# ── the QuickBooks sandbox seeding tool (offline, against the fake only) ────────────────────────────────
def _seed_world():
    fq = FakeQuickBooks()
    fq.entities["Account"] = {"84": {"Id": "84", "Name": "Accounts Receivable (A/R)", "AccountType": "Accounts Receivable", "SyncToken": "0"},
                              "79": {"Id": "79", "Name": "Services", "AccountType": "Income", "SyncToken": "0"}}

    def request(method, url, headers, body):
        return fq.token(url, headers, body or b"") if url == qc.TOKEN_URL else fq(method, url, headers, body)
    env = {"QUICKBOOKS_REALM_ID": fq.realm, "QUICKBOOKS_ENVIRONMENT": "sandbox", "QUICKBOOKS_CLIENT_ID": fq.client_id,
           "QUICKBOOKS_CLIENT_SECRET": fq.client_secret, "QUICKBOOKS_CONFIG_PATH": "/nonexistent/redevops-test-config.json"}
    return fq, dict(env=env, request=request, store=qc.MemoryTokenStore({"refresh_token": "FIXTURE-REFRESH-TOKEN-0", "realm_id": fq.realm}))


def test_seed_plan_is_offline_and_lists_the_layout():
    lines: list = []
    assert qs.run(["plan"], out=lines.append, env={}) == 0
    text = "\n".join(lines)
    for needle in ("SYN-INV-A  4200.00", "SYN-INV-B  3550.00", "SYN-INV-C  2250.00", "RDO-PAY-C1  2070.00", "RDO-PAY-C2  180.00",
                   "SYN-CN-B  250.00", "redevops:credit-for=SYN-INV-B;", "redevops:payout=<po_...>;", "expected payout (unverified)"):
        assert needle in text, needle
    assert sum(1 for l in lines if l.startswith("  account")) == 6


def test_seed_is_dry_run_by_default_idempotent_and_the_books_feed_the_provider():
    fq, kw = _seed_world()
    lines: list = []
    assert qs.run(["books"], out=lines.append, **kw) == 0
    assert fq.creates == [] and "DRY RUN" in lines[0] and "would be created" in lines[-1]
    assert qs.run(["books", "--apply"], out=lines.append, **kw) == 0
    n = len(fq.creates)
    assert n == 15 and {c["_resource"] for c in fq.creates} == {"account", "customer", "item", "invoice", "payment", "creditmemo"}
    assert qs.run(["books", "--apply"], out=lines.append, **kw) == 0
    assert len(fq.creates) == n                                         # idempotent: the second run creates nothing
    inv = {r["DocNumber"]: r for r in fq.entities["Invoice"].values()}
    assert {k: (v["TotalAmt"], v["Balance"]) for k, v in inv.items()} == {
        "SYN-INV-A": (Decimal("4200.00"), 0), "SYN-INV-B": (Decimal("3550.00"), 0), "SYN-INV-C": (Decimal("2250.00"), 0)}
    assert sorted(p["PaymentRefNum"] for p in fq.entities["Payment"].values()) == ["RDO-PAY-A", "RDO-PAY-B", "RDO-PAY-C1", "RDO-PAY-C2"]
    cm = next(iter(fq.entities["CreditMemo"].values()))
    assert cm["DocNumber"] == "SYN-CN-B" and cm["PrivateNote"] == "redevops:credit-for=SYN-INV-B;" and cm["RemainingCredit"] == Decimal("250.00")
    assert not fq.entities.get("Deposit") and not fq.entities.get("JournalEntry")   # no deposit and no entry without a payout
    # the six roles are six DIFFERENT accounts and the exported ids build a valid provider Accounts
    exported = {l.split()[1].split("=")[0]: l.split("=")[1] for l in lines if l.strip().startswith("export QUICKBOOKS_")}
    assert len(exported) == 6 and len(set(exported.values())) == 6
    qc.Accounts(bank=exported["QUICKBOOKS_ACCOUNT_BANK"], clearing=exported["QUICKBOOKS_ACCOUNT_CLEARING"],
                fees=exported["QUICKBOOKS_ACCOUNT_FEES"], refunds=exported["QUICKBOOKS_ACCOUNT_REFUNDS"],
                dispute_hold=exported["QUICKBOOKS_ACCOUNT_DISPUTE_HOLD"], adjustment=exported["QUICKBOOKS_ACCOUNT_ADJUSTMENT"])


def test_seed_deposit_needs_a_real_po_id_and_is_idempotent():
    fq, kw = _seed_world()
    qs.run(["books", "--apply"], out=lambda s: None, **kw)
    with pytest.raises(SystemExit):                                     # --payout-id is REQUIRED
        qs.run(["deposit", "--apply"], out=lambda s: None, **kw)
    lines: list = []
    assert qs.run(["deposit", "--payout-id", sbx.PAYOUT_ID, "--apply"], out=lines.append, **kw) == 2
    assert "synthetic fixture payout id" in "\n".join(lines) and not fq.entities.get("Deposit")
    assert qs.run(["deposit", "--payout-id", "not-a-payout", "--apply"], out=lines.append, **kw) == 2
    assert qs.run(["deposit", "--payout-id", "po_1TestVerifiedAAA", "--payout-date", "2026-12-21"], out=lines.append, **kw) == 0
    assert not fq.entities.get("Deposit")                               # dry run
    assert qs.run(["deposit", "--payout-id", "po_1TestVerifiedAAA", "--payout-date", "2026-12-21", "--apply"], out=lines.append, **kw) == 0
    dep = next(iter(fq.entities["Deposit"].values()))
    assert dep["PrivateNote"] == "redevops:payout=po_1TestVerifiedAAA;" and dep["TotalAmt"] == Decimal("9263.80")
    assert qs.run(["deposit", "--payout-id", "po_1TestVerifiedAAA", "--payout-date", "2026-12-21", "--apply"], out=lines.append, **kw) == 0
    assert len(fq.entities["Deposit"]) == 1
    # the provider's own convention reads it back
    from agentic_os.integration.providers.quickbooks import QuickBooksIntegrationProvider
    p = QuickBooksIntegrationProvider.from_env(accounts=qc.Accounts(bank="1", clearing="2", fees="3", refunds="4", dispute_hold="5"),
                                               today=lambda: "2026-12-22", sleep=lambda s: None, **kw)
    assert [d.normalized_fields["amount"] for d in p.search_objects("deposit", {"payout_ref": "po_1TestVerifiedAAA"})] == [926380]


def test_seed_refuses_production_and_unknown_environments_and_mismatching_objects():
    fq, kw = _seed_world()
    for envname in ("production", "Production", "live"):
        lines: list = []
        assert qs.run(["books", "--apply"], out=lines.append, **{**kw, "env": {**kw["env"], "QUICKBOOKS_ENVIRONMENT": envname}}) == 2
        assert "SANDBOX company only" in lines[-1] and fq.creates == [] and fq.calls == []
    qs.run(["books", "--apply"], out=lambda s: None, **kw)
    next(r for r in fq.entities["Invoice"].values() if r["DocNumber"] == "SYN-INV-B")["TotalAmt"] = Decimal("1.00")
    n, lines = len(fq.creates), []
    assert qs.run(["books", "--apply"], out=lines.append, **kw) == 1
    assert any("MISMATCH" in l for l in lines) and len(fq.creates) == n    # reported, never overwritten


def test_seed_accepts_the_intuit_client_names_as_an_alias():
    fq, kw = _seed_world()
    env = {k: v for k, v in kw["env"].items() if k not in ("QUICKBOOKS_CLIENT_ID", "QUICKBOOKS_CLIENT_SECRET")}
    env.update(INTUIT_CLIENT_ID=fq.client_id, INTUIT_CLIENT_SECRET=fq.client_secret)
    assert qs.run(["books"], out=lambda s: None, **{**kw, "env": env}) == 0
    assert qs.with_env_aliases({"QUICKBOOKS_CLIENT_ID": "x", "INTUIT_CLIENT_ID": "y"})["QUICKBOOKS_CLIENT_ID"] == "x"
    lines: list = []
    assert qs.run(["books"], out=lines.append, **{**kw, "env": {k: v for k, v in env.items() if k != "INTUIT_CLIENT_SECRET"}}) == 2
    assert "QUICKBOOKS_CLIENT_SECRET" in lines[-1]


# ── the demo entry point ────────────────────────────────────────────────────────────────────────────────
def test_demo_stops_at_the_proposal_without_an_approval_and_labels_the_payout_unverified():
    r = demo.run_demo(out=lambda s: None, write_workbook=False)
    text = "\n".join(r.transcript)
    assert r.status == "awaiting_approval" and r.exit_code == 3 and r.writes_before_approval == 0 and r.writes_total == 0
    assert "expected payout (unverified): 9,263.80" in text and "total discrepancy 736.20" in text
    assert "verified payout" not in text.replace("expected payout (unverified)", "").replace("NOT live-verified", "")
    assert r.fingerprint in text and "AWAITING APPROVAL" in text and "Nothing was written" in text


def test_demo_a_different_approval_is_declined_and_writes_nothing():
    r = demo.run_demo(approve="0" * 32, out=lambda s: None, write_workbook=False)
    assert r.status == "declined" and r.writes_total == 0


def test_demo_full_sequence_approval_write_independent_readback_receipt_and_rerun(tmp_path):
    first = demo.run_demo(out=lambda s: None, write_workbook=False)
    r = demo.run_demo(approve=first.fingerprint, out=lambda s: None, workbook_dir=str(tmp_path))
    text = "\n".join(r.transcript)
    assert r.status == "completed" and r.exit_code == 0 and r.payout_verified is False and r.mode == "fixture"
    assert r.writes_before_approval == 0 and r.writes_total == 1
    assert r.read_back["lines_equal_plan"] is True and r.read_back["balanced"] is True and r.read_back["bank_amount"] == 926380
    assert r.outcome.discharge.obligation.status == ObligationStatus.SATISFIED
    order = [text.index(f"== {i}.") for i in range(1, 10)]
    assert order == sorted(order)                                       # proposal -> approval -> write -> read-back -> receipt
    assert "expected payout (unverified)" in text and "fixture-tested only; not live-verified" in text
    if r.workbook.get("status") == "ok":
        assert r.workbook["figures"]["difference"] == "736.20" and r.workbook["figures"]["net"] == "9,263.80"
        assert r.workbook["figures"]["tie_out"] == "TIED" and r.workbook["write_verified"] is True


def test_demo_fixture_mode_cannot_claim_a_verified_payout_even_with_a_paid_synthetic_payout():
    r = demo.run_demo(approve=demo.run_demo(out=lambda s: None, write_workbook=False).fingerprint, out=lambda s: None, write_workbook=False)
    assert r.payout_verified is False and r.payout_id == sbx.PAYOUT_ID


def _live_env(fq, tmp_path, **extra):
    from tests.test_stripe_qbo_live_wiring import ACCOUNTS
    e = {"QUICKBOOKS_REALM_ID": fq.realm, "QUICKBOOKS_ENVIRONMENT": "sandbox", "INTUIT_CLIENT_ID": fq.client_id,
         "INTUIT_CLIENT_SECRET": fq.client_secret, "QUICKBOOKS_REFRESH_TOKEN": "FIXTURE-REFRESH-TOKEN-0",
         "QUICKBOOKS_TOKEN_STORE_PATH": str(tmp_path / "t" / "qbo.json"), "STRIPE_API_KEY": "rk_test_FIXTURE_LIVE_WIRING_KEY", "QUICKBOOKS_CONFIG_PATH": "/nonexistent/redevops-test-config.json", **ACCOUNTS}
    e.update(extra)
    return e


def _live_router(fq, stripe_req):
    def request(method, url, headers, body):
        if "stripe.com" in url:
            return stripe_req(method, url, headers, body)
        if url == qc.TOKEN_URL:
            return fq.token(url, headers, body)
        return fq(method, url, headers, body)
    return request


def test_demo_is_switchable_to_live_wiring_and_only_then_calls_a_paid_automatic_payout_verified(tmp_path):
    fq = FakeQuickBooks()
    parity_store_views(fq, parity_accounts())["seed"](sbx.sandbox_actual_scenario())
    req = _live_router(fq, sbx.fixture_stripe_request(key="rk_test_FIXTURE_LIVE_WIRING_KEY"))
    env = _live_env(fq, tmp_path)
    # the owner's Vault names (INTUIT_*) work through the alias; the reviewed fingerprint is approved; Stripe is read via GET only
    plan = demo.run_demo(mode="live", payout_id=sbx.PAYOUT_ID, invoice_refs=sbx.invoice_refs(), env=env, request=req,
                         out=lambda s: None, write_workbook=False)
    assert plan.status == "awaiting_approval" and plan.payout_verified is True and fq.posts == []
    r = demo.run_demo(mode="live", payout_id=sbx.PAYOUT_ID, invoice_refs=sbx.invoice_refs(), env=env, request=req, approve=plan.fingerprint,
                      out=lambda s: None, write_workbook=False)
    text = "\n".join(r.transcript)
    assert r.status == "completed" and len(fq.posts) == 1 and r.read_back["lines_equal_plan"] is True
    assert f"verified payout {sbx.PAYOUT_ID}" in text
    # the rotated refresh token went to the owner-only FILE (never a secret store)
    import os
    import stat
    path = tmp_path / "t" / "qbo.json"
    assert path.exists() and stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert json.loads(path.read_text())["refresh_token"] != "FIXTURE-REFRESH-TOKEN-0"


def test_demo_live_refuses_without_a_payout_id_an_unpaid_payout_production_and_a_full_secret_key(tmp_path):
    fq = FakeQuickBooks()
    parity_store_views(fq, parity_accounts())["seed"](sbx.sandbox_actual_scenario())
    ok_req = _live_router(fq, sbx.fixture_stripe_request(key="rk_test_FIXTURE_LIVE_WIRING_KEY"))
    env = _live_env(fq, tmp_path)
    r = demo.run_demo(mode="live", env=env, request=ok_req, out=lambda s: None)
    assert r.status == "refused" and "--payout-id" in r.detail and "expected payout (unverified)" in r.detail and fq.posts == []
    payout, txns = sbx.raw_stripe_payload()
    payout["status"] = "in_transit"
    transit = _live_router(fq, sbx.fixture_stripe_request(payout, txns, key="rk_test_FIXTURE_LIVE_WIRING_KEY"))
    r = demo.run_demo(mode="live", payout_id=sbx.PAYOUT_ID, env=env, request=transit, out=lambda s: None)
    assert r.status == "refused" and "not a PAID AUTOMATIC payout" in r.detail and fq.posts == []
    r = demo.run_demo(mode="live", payout_id=sbx.PAYOUT_ID, env={**env, "QUICKBOOKS_ENVIRONMENT": "production"}, request=ok_req, out=lambda s: None)
    assert r.status == "refused" and "SANDBOX" in r.detail
    for key in ("sk_test_FIXTURE_NOT_A_REAL_KEY", "sk_live_FIXTURE_NOT_A_REAL_KEY"):
        r = demo.run_demo(mode="live", payout_id=sbx.PAYOUT_ID, env={**env, "STRIPE_API_KEY": key}, request=ok_req, out=lambda s: None)
        assert r.status == "refused" and "refusing a full secret key" in r.detail and fq.posts == []
