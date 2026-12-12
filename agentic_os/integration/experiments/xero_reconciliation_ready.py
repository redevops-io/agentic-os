"""Payout -> Xero, as a RECONCILIATION-READY posting plus an explicit human-confirmation step.

Xero's Accounting API cannot reconcile a bank statement line (see :mod:`agentic_os.integration.providers.xero`), so this workflow
never claims to. It does the part software can do and proves it, then hands the last click to a person and reports honestly where
it stands:

    run_reconciliation_ready(stripe, statements, xero, payout_id)   # reconcile payout vs statement file, post ONE balanced RECEIVE
                                                                    # bank transaction (approval-gated), read it back  -> AWAITING
    confirm_human_reconciliation(xero, outcome, confirmed_by=...)   # READ-ONLY: has Xero's IsReconciled turned true yet?

States: ``not_posted`` (variance, refused, or approval missing; nothing was written), ``awaiting_human_reconciliation`` (the entry
exists, balances and was read back; a person must confirm the match in Xero's reconcile screen), ``reconciled_in_xero`` (Xero now
reports IsReconciled: the human did it; the API cannot say who). A person's say-so alone never moves the state past awaiting.

Reused as-is: :func:`run_payout_reconciliation` (evidence, rebuild of the net, variance exception, obligation engine, receipt).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from ..provider import IntegrationProvider
from .payout_reconciliation import PayoutReconOutcome, run_payout_reconciliation

NOT_POSTED = "not_posted"
AWAITING = "awaiting_human_reconciliation"
RECONCILED = "reconciled_in_xero"

HUMAN_STEP = ("In Xero open Accounting > Bank accounts > Reconcile for the payout's bank account, find the bank statement line for the "
              "net payout and confirm the match to the posted entry (Find & Match). This product does not and cannot do that step.")


@dataclass
class ReadyOutcome:
    payout_id: str
    state: str
    recon: PayoutReconOutcome
    bank_transaction_id: str = ""
    entry: Optional[Dict[str, Any]] = None
    human_step: str = ""
    confirmation: Optional[Dict[str, Any]] = None

    @property
    def posted(self) -> bool:
        return self.state != NOT_POSTED


def run_reconciliation_ready(stripe: IntegrationProvider, statements: IntegrationProvider, xero: IntegrationProvider, payout_id: str,
                             *, tolerance: int = 0) -> ReadyOutcome:
    out = run_payout_reconciliation(stripe, statements, xero, payout_id, tolerance=tolerance)
    if not out.ok:
        return ReadyOutcome(payout_id, NOT_POSTED, out)
    entry = dict(out.discharge.receipt.observed_state["journal_entry"])
    recon = entry.get("reconciliation") or {}
    state = RECONCILED if recon.get("state") == RECONCILED else AWAITING
    return ReadyOutcome(payout_id, state, out, bank_transaction_id=str(entry.get("xero_id") or entry.get("id", "")), entry=entry,
                        human_step="" if state == RECONCILED else HUMAN_STEP)


def confirm_human_reconciliation(xero: Any, outcome: ReadyOutcome, *, confirmed_by: str = "", note: str = "") -> ReadyOutcome:
    """The human-confirmation step. READ-ONLY toward Xero. Moves ``awaiting`` to ``reconciled_in_xero`` only when Xero reports it."""
    if not outcome.posted or not outcome.bank_transaction_id:
        raise ValueError("nothing was posted for this payout; there is nothing to confirm")
    res = xero.reconciliation_status(outcome.bank_transaction_id, confirmed_by=confirmed_by, note=note)
    outcome.confirmation = res
    outcome.state = res["state"]
    outcome.human_step = "" if outcome.state == RECONCILED else HUMAN_STEP
    return outcome
