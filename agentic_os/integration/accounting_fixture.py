"""Deterministic accounting scenario for the payout-reconciliation parity harness (synthetic data only).

The sample: three invoices totalling 10,000.00, processor fees
329.30, a refund of 250.00 against invoice B, a dispute hold of 180.00 associated with invoice C, a net payout
(= bank deposit) of 9,240.70, difference 759.30. All amounts are exact integer minor units; every id is a stable
synthetic string, so the manifest is byte-reproducible (``python -m agentic_os.integration.accounting_fixture
--check`` / ``--write``). The scenario is data: each backend seeds it in its own wire shape.

    invoices  A 4,200.00   B 3,550.00   C 2,250.00        = 10,000.00 (charges, one per invoice)
    fees      A   138.90   B   117.30   C    73.10        =    329.30
    refund    250.00 (invoice B)         dispute hold 180.00 (invoice C)
    credit note SYN-CN-B 250.00 against invoice B, raised before the payout (it recognises the revenue reduction
              once; the payout entry only settles it). Invoice B therefore shows outstanding -250.00 (a customer
              credit) until the payout entry posts, then 0.00. Invoices A and C are paid (0.00) before and after.
    net       10,000.00 - 329.30 - 250.00 - 180.00        =  9,240.70   (== bank deposit)
    difference 10,000.00 - 9,240.70                       =    759.30   (= 329.30 + 250.00 + 180.00)
"""
from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .accounting_contract import decimal_str
from .reconciliation import BalanceTxn, TYPE_SIGN
from .testkit import PayoutFixture

CURRENCY = "usd"
PAYOUT_ID = "po_synth_0001"
POLICY_ID = "payout-clearing-policy-v1"
MANIFEST_PATH = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "accounting" / "payout_sample_manifest.json"


@dataclass(frozen=True)
class InvoiceSpec:
    ref: str                  # business document number (resolved by every backend)
    customer: str
    amount: int               # minor units
    issued: str
    due: str


@dataclass(frozen=True)
class PaymentSpec:
    id: str
    invoice_ref: str
    amount: int
    received: str


@dataclass
class AccountingScenario:
    name: str
    payout: PayoutFixture
    invoices: list = field(default_factory=list)       # list[InvoiceSpec]
    payments: list = field(default_factory=list)       # list[PaymentSpec]
    disputes: list = field(default_factory=list)       # [{"id", "invoice_ref", "amount", "status"}]
    credit_notes: list = field(default_factory=list)   # [{"ref", "invoice_ref", "amount", "issued"}] raised BEFORE the payout
    payout_date: str = ""

    @property
    def payout_id(self) -> str:
        return self.payout.payout_id

    @property
    def currency(self) -> str:
        return self.payout.currency

    def totals(self) -> dict:
        t: dict[str, int] = {}
        for x in self.payout.txns:
            t[x.type] = t.get(x.type, 0) + x.amount
        return t


_INVOICES = (("A", 420000), ("B", 355000), ("C", 225000))
_FEES = {"A": 13890, "B": 11730, "C": 7310}
_REFUND = ("B", 25000)
_DISPUTE = ("C", 18000)


def sample_scenario() -> AccountingScenario:
    invoices, payments, txns = [], [], []
    for i, (k, amt) in enumerate(_INVOICES, start=1):
        ref = f"SYN-INV-{k}"
        invoices.append(InvoiceSpec(ref, f"Synthetic Customer {k}", amt, f"2026-03-0{i}", f"2026-03-{10 + i}"))
        payments.append(PaymentSpec(f"pay_synth_{k}", ref, amt, f"2026-03-0{i + 3}"))
        txns.append(BalanceTxn(f"txn_{PAYOUT_ID}_ch_{k}", "charge", amt, CURRENCY, f"charge for {ref}", ref))
        txns.append(BalanceTxn(f"txn_{PAYOUT_ID}_fee_{k}", "fee", _FEES[k], CURRENCY, f"processing fee for {ref}"))
    txns.append(BalanceTxn(f"txn_{PAYOUT_ID}_re_{_REFUND[0]}", "refund", _REFUND[1], CURRENCY,
                           f"refund against SYN-INV-{_REFUND[0]}", f"SYN-INV-{_REFUND[0]}"))
    txns.append(BalanceTxn(f"txn_{PAYOUT_ID}_dp_{_DISPUTE[0]}", "dispute", _DISPUTE[1], CURRENCY,
                           f"dispute hold for SYN-INV-{_DISPUTE[0]}", f"SYN-INV-{_DISPUTE[0]}"))
    net = sum(TYPE_SIGN[t.type] * t.amount for t in txns)
    payout = PayoutFixture(PAYOUT_ID, CURRENCY, net_amount=net, bank_deposit=net, txns=txns)
    return AccountingScenario(
        name="reference_sample", payout=payout, invoices=invoices, payments=payments,
        credit_notes=[{"ref": f"SYN-CN-{_REFUND[0]}", "invoice_ref": f"SYN-INV-{_REFUND[0]}", "amount": _REFUND[1],
                       "issued": "2026-03-08"}],
        disputes=[{"id": f"dp_synth_{_DISPUTE[0]}", "invoice_ref": f"SYN-INV-{_DISPUTE[0]}",
                   "amount": _DISPUTE[1], "status": "needs_response"}],
        payout_date="2026-03-10")


def broken_scenario(mode: str) -> AccountingScenario:
    """The sample with one reconciliation defect (nothing may be posted for it): ``missing_fee``,
    ``deposit_short`` (bank 1.37 short) or ``unknown_type``."""
    sc = sample_scenario()
    txns = list(sc.payout.txns)
    deposit = sc.payout.bank_deposit
    if mode == "missing_fee":
        txns = [t for t in txns if t.id != f"txn_{PAYOUT_ID}_fee_A"]
    elif mode == "deposit_short":
        deposit -= 137
    elif mode == "unknown_type":
        txns.append(BalanceTxn(f"txn_{PAYOUT_ID}_x0", "mystery", 999, CURRENCY, "unclassified"))
    else:
        raise ValueError(mode)
    sc.payout = PayoutFixture(PAYOUT_ID, CURRENCY, sc.payout.net_amount, deposit, txns)
    sc.name = f"sample_{mode}"
    return sc


# ── manifest ────────────────────────────────────────────────────────────────────────────────────────────
def manifest(sc: "AccountingScenario | None" = None) -> dict:
    sc = sc or sample_scenario()
    cur = sc.currency
    t = sc.totals()
    gross, fees, refund, dispute = t.get("charge", 0), t.get("fee", 0), t.get("refund", 0), t.get("dispute", 0)
    d = lambda v: decimal_str(v, cur)          # noqa: E731
    body = {
        "scenario": sc.name,
        "synthetic": True,
        "note": "Synthetic. Same sample amounts as the reconciliation walkthrough. No real customer, processor or bank data.",
        "currency": cur,
        "payout_id": sc.payout_id,
        "payout_date": sc.payout_date,
        "invoices": [{"ref": i.ref, "customer": i.customer, "amount": d(i.amount), "amount_minor": i.amount,
                      "issued": i.issued, "due": i.due} for i in sc.invoices],
        "payments": [{"id": p.id, "invoice_ref": p.invoice_ref, "amount": d(p.amount), "received": p.received}
                     for p in sc.payments],
        "balance_transactions": [{"id": x.id, "type": x.type, "amount": d(x.amount), "amount_minor": x.amount,
                                  "signed_minor": TYPE_SIGN[x.type] * x.amount, "invoice_ref": x.invoice_ref}
                                 for x in sc.payout.txns],
        "credit_notes": [{**x, "amount": d(x["amount"])} for x in sc.credit_notes],
        "disputes": [{**x, "amount": d(x["amount"])} for x in sc.disputes],
        "totals": {"invoices": d(sum(i.amount for i in sc.invoices)), "gross_charges": d(gross),
                   "processor_fees": d(fees), "refunds": d(refund), "dispute_holds": d(dispute),
                   "net_payout": d(sc.payout.net_amount), "bank_deposit": d(sc.payout.bank_deposit),
                   "difference": d(gross - sc.payout.net_amount)},
        "invariant": "sum(charges) - fees - refunds - disputes + adjustments == payout == bank deposit",
        "expected_clearing_entry": {
            "policy": POLICY_ID,
            "debits": {"bank": d(sc.payout.net_amount), "processor_fees": d(fees),
                       "refund_settlement(INV-B)": d(refund), "dispute_hold(INV-C, open item)": d(dispute)},
            "credits": {"processor_clearing": d(gross)},
        },
        "accountant_review_required": True,
    }
    body["sha256"] = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return body


def manifest_json(sc: "AccountingScenario | None" = None) -> str:
    return json.dumps(manifest(sc), indent=2, sort_keys=True) + "\n"


def main(argv: "list[str] | None" = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    text = manifest_json()
    if "--write" in args:
        MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
        MANIFEST_PATH.write_text(text)
        print(f"wrote {MANIFEST_PATH}")
        return 0
    if "--check" in args:
        ok = MANIFEST_PATH.exists() and MANIFEST_PATH.read_text() == text
        print("manifest up to date" if ok else "manifest is stale: run with --write")
        return 0 if ok else 1
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
