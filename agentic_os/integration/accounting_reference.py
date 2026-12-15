"""Reference accounting backend: an in-memory double-entry ledger that implements the accounting contract.

It is the executable specification of :mod:`agentic_os.integration.accounting_contract` (what a conforming
backend does), used to validate the parity harness itself and as the always-available third backend in the
parity test. It is not a product integration. A real backend (ERPNext, QuickBooks Online) must pass the same
assertions through its own wire format.
"""
from __future__ import annotations

from .accounting_contract import (
    BackendHarness, BackendUnderTest, LedgerLine, PROCESSOR_FEES, REFUND_SETTLEMENT, build_clearing_entry, journal_observation_fields,
)
from .contracts import Observation
from .provider import ActionResult, InMemoryIntegrationProvider


class ReferenceLedgerBackend(InMemoryIntegrationProvider):
    def __init__(self):
        super().__init__("reference-ledger", capabilities=(
            "billing.invoice.read", "billing.payment.read", "accounting.journal.create", "accounting.ledger.read",
            "object.read"))
        self.entries: dict[str, dict] = {}        # entry_id -> {"payout", "currency", "lines"}
        self._by_key: dict[str, str] = {}

    def create_object(self, object_type, fields, *, idempotency_key=""):
        if object_type != "journal_entry":
            return super().create_object(object_type, fields, idempotency_key=idempotency_key)
        if idempotency_key and idempotency_key in self._by_key:
            eid = self._by_key[idempotency_key]
            return ActionResult(ok=True, external_id=eid, idempotency_key=idempotency_key)
        entry = build_clearing_entry(fields)
        self.entries[entry.entry_id] = {"payout": entry.payout_id, "currency": entry.currency,
                                        "lines": list(entry.lines)}
        for ln in entry.lines:                      # the refund settlement clears the credit note's customer credit
            if ln.role == REFUND_SETTLEMENT and ln.invoice_ref:
                inv = self._store["invoice"][ln.invoice_ref]
                inv["outstanding"] += ln.amount
                inv["status"] = "Paid" if inv["outstanding"] == 0 else ("Unpaid" if inv["outstanding"] > 0 else "Credit")
        if idempotency_key:
            self._by_key[idempotency_key] = entry.entry_id
        return ActionResult(ok=True, external_id=entry.entry_id, idempotency_key=idempotency_key)

    def read_object(self, object_type, external_id):
        if object_type != "journal_entry":
            return super().read_object(object_type, external_id)
        e = self.entries.get(external_id)
        if e is None:
            return None
        return self._obs("journal_entry", external_id,
                         journal_observation_fields(external_id, e["payout"], e["currency"], e["lines"]))


def _seed(be: ReferenceLedgerBackend, sc) -> None:
    out = {i.ref: i.amount for i in sc.invoices}
    for i in sc.invoices:
        be.create_object("invoice", {"id": i.ref, "customer": i.customer, "currency": sc.currency, "amount": i.amount,
                                     "outstanding": out[i.ref], "status": "Unpaid"})
    for p in sc.payments:
        be.create_object("payment", {"id": p.id, "invoice_ref": p.invoice_ref, "currency": sc.currency,
                                     "amount": p.amount})
        out[p.invoice_ref] -= p.amount
        be.update_object("invoice", p.invoice_ref, {"outstanding": out[p.invoice_ref],
                                                    "status": "Paid" if out[p.invoice_ref] == 0 else "Unpaid"})
    for cn in sc.credit_notes:
        inv = be._store["invoice"][cn["invoice_ref"]]
        inv["outstanding"] -= cn["amount"]
        inv["status"] = "Credit"
    be.create_object("deposit", {"id": f"dep_{sc.payout_id}", "payout_ref": sc.payout_id, "currency": sc.currency,
                                 "amount": sc.payout.bank_deposit})


def parity_backend() -> BackendHarness:
    def make() -> BackendUnderTest:
        be = ReferenceLedgerBackend()
        live = lambda pid: [e for e in be.entries.values() if e["payout"] == pid]            # noqa: E731
        return BackendUnderTest(
            accounting=be, seed=lambda sc: _seed(be, sc),
            ledger_lines=lambda pid: [ln for e in live(pid) for ln in e["lines"]],
            entry_count=lambda pid: len(live(pid)),
            invoice_outstanding=lambda ref: be._store["invoice"][ref]["outstanding"],
            pnl_roles=lambda pid: {ln.role for e in live(pid) for ln in e["lines"]} & {PROCESSOR_FEES})
    return BackendHarness("reference-ledger", make, live_verified=False,
                          notes="in-memory executable specification; not a product integration")
