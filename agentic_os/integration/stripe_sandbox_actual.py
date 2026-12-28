"""The "stripe-sandbox actual" payout scenario: synthetic ids, the STRUCTURE and FIGURES of a real Stripe test-mode sandbox.

This is the demo scenario. It is a second scenario next to :mod:`.accounting_fixture`, whose sample (fees 329.30, net payout
9,240.70, difference 759.30) is the ENGINE UNIT-TEST FIXTURE and stays as it is: many tests depend on those figures. Nothing
here is copied from any account: every id is an invented ``*SBXSYNTH*`` string, and the amounts are the arithmetic of the
scenario, which is fully determined by four card payments, one partial refund and one dispute.

    payments (card, 2.9% + 0.30)        gross       fee
      invoice A  payment A              4,200.00    122.10
      invoice B  payment B              3,550.00    103.25    later a 250.00 partial refund; Stripe does not return the fee
      invoice C  payment C1             2,070.00     60.33    invoice C (2,250.00) is paid by TWO payments, C1 + C2
      invoice C  payment C2               180.00      5.52    DISPUTED: withdrawal -180.00 plus a 15.00 dispute fee
    gross 10,000.00 | card fees 291.20 | dispute fee 15.00 | refund 250.00 | dispute withdrawal 180.00
    expected net payout  9,263.80   (= 10,000.00 - 291.20 - 15.00 - 250.00 - 180.00)
    total discrepancy      736.20   (= 291.20 + 15.00 + 250.00 + 180.00)

LABELLING RULE. 9,263.80 is the EXPECTED payout until a real automatic payout (``po_...``) has been read back from Stripe and
its amount equals it. Nothing in this module, in the demo or in the docs may call it a verified deposit before that.

The raw Stripe-shaped balance transactions below go through the real normaliser
(:func:`.providers.stripe_balance_core.normalise_balance_transactions`), so the lines the engine sees are exactly what the
Stripe provider would emit for such a payout; the :class:`AccountingScenario` is derived from them (one source of truth).
Fixture-grade: passing tests on this scenario is NOT live verification of Stripe, QuickBooks, Excel or any backend.

    python -m agentic_os.integration.stripe_sandbox_actual          # print the figures
"""
from __future__ import annotations

import copy
import json
import re
import sys
import urllib.parse
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .accounting_contract import decimal_str
from .accounting_fixture import AccountingScenario, InvoiceSpec, PaymentSpec
from .providers import stripe_balance_core as core
from .reconciliation import BalanceTxn, TYPE_SIGN
from .testkit import PayoutFixture

CURRENCY = "usd"
SCENARIO_NAME = "stripe_sandbox_actual_structure"
PAYOUT_ID = "po_SBXSYNTH_ACTUAL_0001"          # a synthetic id: never a real payout. The real one is supplied later (--payout-id).
FUNDS_MATURE = "2026-12-20"                     # when the real sandbox's funds mature; the automatic payout does not exist before
PAYOUT_LABEL_UNVERIFIED = "expected payout (unverified)"
PAYOUT_LABEL_VERIFIED = "verified payout"

# (seed id, invoice DocNumber, gross, fee) in minor units: the actual sandbox payments
PAYMENTS: Tuple[Tuple[str, str, int, int], ...] = (
    ("A", "SYN-INV-A", 420000, 12210),
    ("B", "SYN-INV-B", 355000, 10325),
    ("C1", "SYN-INV-C", 207000, 6033),
    ("C2", "SYN-INV-C", 18000, 552),
)
INVOICES: Tuple[Tuple[str, int], ...] = (("SYN-INV-A", 420000), ("SYN-INV-B", 355000), ("SYN-INV-C", 225000))
REFUND = ("B", "SYN-INV-B", 25000)             # partial refund of payment B; the 103.25 fee is not returned
DISPUTE = ("C2", "SYN-INV-C", 18000, 1500)      # withdrawal of payment C2 and the dispute fee
CREDIT_NOTE_REF = "SYN-CN-B"

GROSS = sum(p[2] for p in PAYMENTS)                                   # 1,000,000
CARD_FEES = sum(p[3] for p in PAYMENTS)                               # 29,120
DISPUTE_FEE = DISPUTE[3]                                              # 1,500
EXPECTED_NET = GROSS - CARD_FEES - DISPUTE_FEE - REFUND[2] - DISPUTE[2]   # 926,380
DISCREPANCY = GROSS - EXPECTED_NET                                    # 73,620


def figures() -> Dict[str, str]:
    """The headline figures as two-decimal strings (derived, never typed twice)."""
    d = lambda v: decimal_str(v, CURRENCY)          # noqa: E731
    return {"gross": d(GROSS), "card_fees": d(CARD_FEES), "dispute_fee": d(DISPUTE_FEE), "refund": d(REFUND[2]),
            "dispute": d(DISPUTE[2]), "expected_net_payout": d(EXPECTED_NET), "discrepancy": d(DISCREPANCY),
            "processor_fee_lines": d(CARD_FEES + DISPUTE_FEE)}


# ── raw Stripe-shaped data (synthetic ids) ───────────────────────────────────────────────────────────────
def _txn(i: str, typ: str, amount: int, fee: int, src: str, cat: str, desc: str, available_on: int) -> dict:
    return {"id": i, "object": "balance_transaction", "amount": amount, "currency": CURRENCY, "description": desc, "fee": fee,
            "fee_details": [{"amount": fee, "description": "Stripe processing fees" if cat == "charge" else "Dispute fee",
                             "type": "stripe_fee"}] if fee else [],
            "net": amount - fee, "reporting_category": cat, "source": src, "status": "pending", "type": typ,
            "available_on": available_on}


def source_ids() -> Dict[str, str]:
    """seed id -> the synthetic Stripe source id of its charge; plus the refund and the dispute."""
    out = {p[0]: f"ch_SBXSYNTH_{p[0]}" for p in PAYMENTS}
    out["refund"] = f"re_SBXSYNTH_{REFUND[0]}"
    out["dispute"] = f"du_SBXSYNTH_{DISPUTE[0]}"
    return out


def raw_stripe_payload() -> Tuple[dict, List[dict]]:
    """(payout, balance transactions) in Stripe's wire shape with synthetic ids. The payout is the EXPECTED one: a real
    sandbox has none until its funds mature, so this stands in for it, labelled synthetic wherever it is shown."""
    src = source_ids()
    txns: List[dict] = []
    for sid, inv, gross, fee in PAYMENTS:
        txns.append(_txn(f"txn_SBXSYNTH_{sid}", "charge", gross, fee, src[sid], "charge", f"{inv} payment {sid}", 1797724800))
    txns.append(_txn(f"txn_SBXSYNTH_RE_{REFUND[0]}", "refund", -REFUND[2], 0, src["refund"], "refund",
                     f"REFUND FOR CHARGE ({REFUND[1]} payment)", 1797724800))
    txns.append(_txn(f"txn_SBXSYNTH_DP_{DISPUTE[0]}", "adjustment", -DISPUTE[2], DISPUTE[3], src["dispute"], "dispute",
                     f"Chargeback withdrawal for {src[DISPUTE[0]]}", 1797724800))
    net = sum(t["net"] for t in txns)
    assert net == EXPECTED_NET, (net, EXPECTED_NET)
    payout = {"id": PAYOUT_ID, "object": "payout", "amount": net, "currency": CURRENCY, "automatic": True, "status": "paid",
              "livemode": False, "arrival_date": 1797811200, "created": 1797724800, "method": "standard", "type": "bank_account"}
    return payout, txns


def invoice_refs() -> Dict[str, str]:
    """The invoice link the operator supplies (Stripe names no accounting document): source id -> invoice DocNumber."""
    src = source_ids()
    refs = {src[p[0]]: p[1] for p in PAYMENTS}
    refs[src["refund"]] = REFUND[1]
    refs[src["dispute"]] = DISPUTE[1]
    return refs


def fixture_stripe_request(payout: Optional[dict] = None, txns: Optional[List[dict]] = None, *, key: str = "",
                           livemode: Any = False, listed_payouts: bool = True) -> Callable:
    """A GET-only stand-in for api.stripe.com serving the synthetic payout and its balance transactions, in the
    ``request(method, url, headers, body)`` shape the Stripe provider takes. It fails on any method but GET. ``key`` ("" = any
    Bearer key) is the key it accepts."""
    p0, t0 = raw_stripe_payload()
    payout, txns = copy.deepcopy(payout or p0), copy.deepcopy(txns or t0)
    calls: List[Tuple[str, str]] = []

    def request(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Tuple[int, Any]:
        calls.append((method, url))
        assert method == "GET" and body is None, f"the Stripe side is read-only; got {method}"
        auth = headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or (key and auth != f"Bearer {key}"):
            return 401, {"error": {"type": "invalid_request_error", "message": "Invalid API Key"}}
        sp = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(sp.query))
        if sp.path == "/v1/balance":
            return 200, {"object": "balance", "livemode": livemode, "available": [], "pending": []}
        m = re.fullmatch(r"/v1/payouts/([^/]+)", sp.path)
        if m:
            return (200, copy.deepcopy(payout)) if urllib.parse.unquote(m.group(1)) == payout["id"] else \
                (404, {"error": {"type": "invalid_request_error", "message": "No such payout"}})
        if sp.path == "/v1/payouts":
            return 200, {"object": "list", "data": [copy.deepcopy(payout)] if listed_payouts else [], "has_more": False}
        m = re.fullmatch(r"/v1/balance_transactions/([^/]+)", sp.path)
        if m:
            for t in txns:
                if t["id"] == m.group(1):
                    return 200, copy.deepcopy(t)
            return 404, {"error": {"type": "invalid_request_error", "message": "No such balance transaction"}}
        if sp.path == "/v1/balance_transactions":
            rows = txns if ("payout" not in q or q.get("payout") == payout["id"]) else []
            return 200, {"object": "list", "data": copy.deepcopy(rows), "has_more": False}
        return 404, {}
    request.calls = calls            # type: ignore[attr-defined]
    return request


# ── the accounting scenario, derived from the raw payload ────────────────────────────────────────────────
def sandbox_actual_scenario() -> AccountingScenario:
    payout_raw, raw = raw_stripe_payload()
    refs = invoice_refs()
    lines = core.normalise_balance_transactions(raw, payout_id=payout_raw["id"])
    txns: List[BalanceTxn] = []
    for ln in lines:
        ref = refs.get(ln["source"], "") if ln["type"] in ("charge", "refund", "dispute") or \
            (ln["type"] == "fee" and ln["reporting_category"] == "dispute") else ""
        txns.append(BalanceTxn(ln["id"], ln["type"], ln["amount"], ln["currency"], ln["description"], ref))
    net = sum(TYPE_SIGN[t.type] * t.amount for t in txns)
    assert net == EXPECTED_NET
    payout = PayoutFixture(PAYOUT_ID, CURRENCY, net_amount=net, bank_deposit=net, txns=txns)
    invoices = [InvoiceSpec(ref, f"Synthetic Customer {ref[-1]}", amt, f"2026-12-0{i}", f"2026-12-{10 + i}")
                for i, (ref, amt) in enumerate(INVOICES, start=1)]
    payments = [PaymentSpec(f"pay_synth_{sid}", inv, gross, "2026-12-06") for sid, inv, gross, _fee in PAYMENTS]
    return AccountingScenario(
        name=SCENARIO_NAME, payout=payout, invoices=invoices, payments=payments,
        credit_notes=[{"ref": CREDIT_NOTE_REF, "invoice_ref": REFUND[1], "amount": REFUND[2], "issued": "2026-12-10"}],
        disputes=[{"id": f"dp_synth_{DISPUTE[0]}", "invoice_ref": DISPUTE[1], "amount": DISPUTE[2], "status": "needs_response"}],
        payout_date=FUNDS_MATURE)


def broken_sandbox_scenario(mode: str) -> AccountingScenario:
    """The scenario with one defect (nothing may be posted for it): ``missing_fee``, ``deposit_short`` (the books are 1.37
    short) or ``deposit_missing`` (the books hold no deposit yet, which is the state before a payout is verified)."""
    sc = sandbox_actual_scenario()
    txns, deposit = list(sc.payout.txns), sc.payout.bank_deposit
    if mode == "missing_fee":
        txns = [t for t in txns if t.id != "txn_SBXSYNTH_A:fee"]
    elif mode == "deposit_short":
        deposit -= 137
    elif mode == "deposit_missing":
        deposit = 0
    else:
        raise ValueError(mode)
    sc.payout = PayoutFixture(PAYOUT_ID, CURRENCY, sc.payout.net_amount, deposit, txns)
    sc.name = f"{SCENARIO_NAME}_{mode}"
    return sc


def main(argv: "Optional[List[str]]" = None) -> int:
    f = figures()
    out = sys.stdout
    out.write("stripe-sandbox actual scenario (synthetic ids; actual structure and figures), USD\n")
    for sid, inv, gross, fee in PAYMENTS:
        out.write(f"  payment {sid:<2} {inv}  {decimal_str(gross):>9}  fee {decimal_str(fee):>7}\n")
    out.write(f"  refund {f['refund']} on {REFUND[1]} (fee not returned) | dispute {f['dispute']} on {DISPUTE[1]} + dispute fee {f['dispute_fee']}\n")
    out.write(f"  gross {f['gross']} | card fees {f['card_fees']} | {PAYOUT_LABEL_UNVERIFIED}: {f['expected_net_payout']} | "
              f"total discrepancy {f['discrepancy']}\n")
    out.write(f"  {PAYOUT_LABEL_UNVERIFIED}: no automatic payout exists until the funds mature ({FUNDS_MATURE}); "
              "it is not a verified deposit.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
