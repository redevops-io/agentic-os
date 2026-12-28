"""Integration plane — the accounting-backend contract the payout-reconciliation workflow needs.

``run_payout_reconciliation`` (experiments/payout_reconciliation.py) is backend-neutral: it reads the processor
(Stripe-shaped), reads the bank deposit, rebuilds the net, and posts ONE balanced clearing entry to "accounting".
This module is what "accounting" must be. A backend (ERPNext, QuickBooks Online, ...) is an
:class:`~agentic_os.integration.provider.IntegrationProvider` that honours the object model below; the SAME
workflow and the SAME assertions (tests/test_payout_reconciliation_parity.py) then run against every registered
backend. Anything backend-specific lives behind the backend (chart-of-accounts mapping, wire format, auth).

Object model (all amounts are INTEGER MINOR UNITS, exactly; never floats):

  ``invoice``       read by business document number (``invoice_ref``)   {id, customer, currency, amount,
                    outstanding, status}. ``outstanding`` is the open balance NET of credit notes raised against
                    the invoice, so it is negative (a customer credit) while a credit note awaits its refund.
  ``payment``       customer receipt applied to an invoice                {id, invoice_ref, currency, amount}
  ``deposit``       bank deposit as the accounting system sees it;        {id, payout_ref, currency, amount}
                    ``search_objects("deposit", {"payout_ref": <po>})``
  ``journal_entry`` the clearing entry. ``create_object`` takes the workflow's payload (``id``, ``payout``,
                    ``amount``, ``currency``, ``balanced``, ``lines`` totals, optional ``components``) with an
                    idempotency key; ``read_object``/``verify_action`` read the POSTED ledger lines back and
                    return :func:`journal_observation_fields`. ``balanced`` and ``amount`` there are COMPUTED
                    from the lines read back, never echoed from the request.

Contract rules (each is asserted in the parity test):

  R1 Post exactly the entry :func:`build_clearing_entry` describes (same roles, sides, amounts); a backend may
     only choose WHICH account each role maps to.
  R2 Balanced: total debits == total credits, read back from the ledger.
  R3 Read-back is independent of the write response (read the stored/posted document, not the POST reply).
  R3b Posting the refund settlement brings that invoice's outstanding from the credit (-refund) to 0; no
     invoice is ever left with a positive outstanding by the payout entry.
  R4 A disputed amount stays an OPEN ITEM (role ``dispute_hold``): never a write-off, never reopens the invoice.
  R5 No revenue is recognised or reversed by the payout entry, and no refund/dispute expense is recognised;
     the only profit-and-loss role it touches is ``processor_fees``.
  R6 Idempotent: re-running with the same idempotency key creates no second entry.
  R6b A refund component without an ``invoice_ref`` is refused (ClearingEntryError, nothing posted): its credit
     note cannot be located, so settling it would be a guess. A dispute without one is allowed (open item).
  R7 Nothing is posted for a payout that does not reconcile (enforced by the workflow, asserted per backend).

ACCOUNTING POLICY (flag for review by a competent accountant; chosen here, not an accountant's advice):

  * Invoices are recognised as revenue when issued (accounts receivable). Customer receipts through the
    processor are recorded Dr processor clearing / Cr receivables and are NOT part of this entry.
  * The payout entry moves the processor-clearing balance out: Cr processor clearing = gross charges, against
    Dr bank (net payout), Dr processor fees (expense), Dr refund settlement, Dr dispute hold.
  * Fees: expense recognised once, here.
  * Refund: the revenue reduction is recognised ONCE, by the credit note raised against the original invoice
    (outside this entry). The payout entry only settles that credit (Dr ``refund_settlement``, referencing the
    invoice). It never debits revenue or an expense, so revenue/expense are not recognised twice. If no credit
    note exists the settlement leaves a visible credit/debit on the invoice for the accountant.
  * Dispute hold: funds the processor withheld pending the dispute outcome. Dr ``dispute_hold`` (a current
    asset: receivable from the processor), referencing the disputed invoice. It is not a write-off, not bad
    debt, and the invoice stays paid. The dispute is resolved by a SEPARATE later entry (won: release the
    hold; lost: the accountant decides the loss treatment).
  * Processor adjustments (rare, either sign) post to ``adjustment`` (suspense) for review.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Mapping, Optional

from .provider import IntegrationError, IntegrationErrorCode, IntegrationProvider

# ── roles: the only thing a backend maps to its own chart of accounts ───────────────────────────────────
BANK = "bank"
PROCESSOR_CLEARING = "processor_clearing"
PROCESSOR_FEES = "processor_fees"            # the only P&L role the payout entry may use (R5)
REFUND_SETTLEMENT = "refund_settlement"
DISPUTE_HOLD = "dispute_hold"                # open item (R4)
ADJUSTMENT = "adjustment"                    # suspense, for review
OTHER = "other"                              # a ledger line the backend could not map to a role
ROLES = (BANK, PROCESSOR_CLEARING, PROCESSOR_FEES, REFUND_SETTLEMENT, DISPUTE_HOLD, ADJUSTMENT)
PNL_ROLES_ALLOWED = frozenset({PROCESSOR_FEES})
DEBIT, CREDIT = "debit", "credit"

_ZERO_DECIMAL_CURRENCIES = frozenset({"jpy", "krw", "vnd", "clp", "isk"})


# ── exact money ─────────────────────────────────────────────────────────────────────────────────────────
def minor_exponent(currency: str) -> int:
    return 0 if (currency or "").lower() in _ZERO_DECIMAL_CURRENCIES else 2


def to_minor(value: Any, currency: str = "usd") -> int:
    """Exact major-unit amount (str/int/Decimal/float as the wire gives it) -> integer minor units. A value with
    more precision than the currency has is refused, not rounded: a ledger must never silently lose a cent."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"invalid amount {value!r}")
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"invalid amount {value!r}") from None
    if not d.is_finite():
        raise ValueError(f"invalid amount {value!r}")
    scaled = d.scaleb(minor_exponent(currency))
    if scaled != scaled.to_integral_value():
        raise ValueError(f"amount {value!r} has sub-minor-unit precision for {currency!r}")
    return int(scaled.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def from_minor(minor: int, currency: str = "usd") -> Decimal:
    exp = minor_exponent(currency)
    return (Decimal(int(minor)).scaleb(-exp)).quantize(Decimal(1).scaleb(-exp))


def decimal_str(minor: int, currency: str = "usd") -> str:
    return format(from_minor(minor, currency), "f")


class ClearingEntryError(IntegrationError, ValueError):
    """The payload cannot become a safe clearing entry. An IntegrationError so the Obligation engine records a
    durable ACTION_FAILED exception (nothing posted); also a ValueError for plain callers."""

    def __init__(self, detail: str):
        IntegrationError.__init__(self, IntegrationErrorCode.VALIDATION_FAILED, detail)


# ── the entry the workflow asks every backend to post ───────────────────────────────────────────────────
@dataclass(frozen=True)
class LedgerLine:
    role: str
    side: str                       # debit | credit
    amount: int                     # positive minor units
    invoice_ref: str = ""           # business document number the line relates to (refund/dispute)
    source_id: str = ""             # processor balance-transaction id that caused the line

    def as_dict(self) -> dict:
        return {"role": self.role, "side": self.side, "amount": self.amount,
                "invoice_ref": self.invoice_ref, "source_id": self.source_id}


@dataclass(frozen=True)
class ClearingEntry:
    entry_id: str
    payout_id: str
    currency: str
    lines: tuple[LedgerLine, ...]

    @property
    def total_debit(self) -> int:
        return sum(ln.amount for ln in self.lines if ln.side == DEBIT)

    @property
    def total_credit(self) -> int:
        return sum(ln.amount for ln in self.lines if ln.side == CREDIT)

    @property
    def bank_amount(self) -> int:
        return sum(ln.amount for ln in self.lines if ln.role == BANK and ln.side == DEBIT)


def build_clearing_entry(fields: Mapping[str, Any]) -> ClearingEntry:
    """Turn the workflow's ``journal_entry`` payload into the balanced entry every backend must post. Pure and
    deterministic: this is where the accounting policy (module docstring) lives, once, for all backends.

    ``fields['components']`` (preferred) is a list of ``{id, type, amount, invoice_ref}``; if absent the
    ``lines`` totals (``{type: amount}``) are used and no invoice linkage is available."""
    payout_id = str(fields["payout"])
    currency = str(fields.get("currency", "usd"))
    comps = fields.get("components")
    if comps is None:
        comps = [{"id": "", "type": k, "amount": v, "invoice_ref": ""} for k, v in (fields.get("lines") or {}).items()]
    by_type: dict[str, list[dict]] = {}
    for c in comps:
        amt = c["amount"]
        if isinstance(amt, bool) or not isinstance(amt, int):
            raise ClearingEntryError(f"component amount must be integer minor units, got {amt!r}")
        by_type.setdefault(str(c["type"]), []).append(c)
    unknown = set(by_type) - {"charge", "fee", "refund", "dispute", "adjustment"}
    if unknown:
        raise ClearingEntryError(f"unknown component type(s) {sorted(unknown)}: refusing to post")

    def _lines(kind: str, role: str, side: str) -> list[LedgerLine]:
        return [LedgerLine(role, side, int(c["amount"]), str(c.get("invoice_ref") or ""), str(c.get("id") or ""))
                for c in by_type.get(kind, []) if int(c["amount"]) > 0]

    unlinked = [c for c in by_type.get("refund", []) if int(c["amount"]) > 0 and not c.get("invoice_ref")]
    if unlinked:      # a refund must name its invoice: its credit note cannot be found otherwise (policy; see docstring)
        raise ClearingEntryError(f"refund component(s) {[c.get('id') for c in unlinked]} carry no invoice_ref: "
                                 "cannot settle a credit note, refusing to post")
    charges = sum(int(c["amount"]) for c in by_type.get("charge", []))
    lines: list[LedgerLine] = []
    lines += _lines("fee", PROCESSOR_FEES, DEBIT)
    lines += _lines("refund", REFUND_SETTLEMENT, DEBIT)
    lines += _lines("dispute", DISPUTE_HOLD, DEBIT)
    for c in by_type.get("adjustment", []):               # adjustments may carry either sign
        a = int(c["amount"])
        if a:
            lines.append(LedgerLine(ADJUSTMENT, CREDIT if a > 0 else DEBIT, abs(a), "", str(c.get("id") or "")))
    net = int(fields["amount"])
    if net < 0:
        raise ClearingEntryError("a payout cannot be negative")
    if net:
        lines.insert(0, LedgerLine(BANK, DEBIT, net))
    if charges:
        lines.append(LedgerLine(PROCESSOR_CLEARING, CREDIT, charges))
    entry = ClearingEntry(str(fields.get("id") or f"je_{payout_id}"), payout_id, currency, tuple(lines))
    if entry.total_debit != entry.total_credit:
        raise ClearingEntryError(f"clearing entry does not balance: debit {entry.total_debit} != credit "
                         f"{entry.total_credit} (components do not rebuild the payout)")
    return entry


def journal_observation_fields(entry_id: str, payout_id: str, currency: str, lines: Iterable[LedgerLine],
                               *, posted: bool = True) -> dict:
    """The canonical read-back shape of a posted clearing entry. ``balanced`` / ``amount`` / ``open_items``
    are computed from the lines the ledger returned (R2, R3). Each backend builds ``lines`` from its own
    stored document and returns this from ``read_object("journal_entry", ...)``."""
    lines = tuple(lines)
    debit = sum(ln.amount for ln in lines if ln.side == DEBIT)
    credit = sum(ln.amount for ln in lines if ln.side == CREDIT)
    return {
        "id": entry_id, "payout": payout_id, "currency": currency, "posted": bool(posted),
        "amount": sum(ln.amount for ln in lines if ln.role == BANK and ln.side == DEBIT),
        "total_debit": debit, "total_credit": credit,
        "balanced": bool(posted) and debit == credit and debit > 0,
        "lines": [ln.as_dict() for ln in lines],
        "open_items": [{"kind": "dispute_hold", "amount": ln.amount, "invoice_ref": ln.invoice_ref,
                        "source_id": ln.source_id, "status": "open"}
                       for ln in lines if ln.role == DISPUTE_HOLD and ln.side == DEBIT],
    }


# ── backend harness + registry (what the parity test iterates) ──────────────────────────────────────────
@dataclass
class BackendUnderTest:
    """One backend wired to a fake/recorded transport, ready for the workflow. ``accounting`` is the
    IntegrationProvider handed to ``run_payout_reconciliation`` as BOTH the ``accounting`` and the ``bank``
    argument (it must serve ``deposit`` reads, R-deposit). ``seed`` loads a scenario's invoices, payments and
    bank deposit into the backend's own store in its own wire shape. The remaining callables read the backend's
    STORE directly (not through the provider), so assertions do not depend on the code under test."""
    accounting: IntegrationProvider
    seed: Callable[[Any], None]
    ledger_lines: Callable[[str], list]          # payout_id -> [LedgerLine] across all non-cancelled posted entries
    entry_count: Callable[[str], int]            # payout_id -> number of non-cancelled clearing entries
    invoice_outstanding: Callable[[str], int]    # invoice_ref -> outstanding minor units (store view)
    pnl_roles: Callable[[str], set]              # payout_id -> roles whose mapped account is Income/Expense (R5)
    close: Callable[[], None] = lambda: None     # release anything make() patched or opened
    extras: dict = field(default_factory=dict)


@dataclass(frozen=True)
class BackendHarness:
    name: str
    make: Callable[[], BackendUnderTest]         # fresh, empty backend each call
    live_verified: bool = False                  # True only once a real tenant run has been recorded
    notes: str = ""


ACCOUNTING_BACKENDS: dict[str, BackendHarness] = {}
# Modules that may provide a backend; each exposes ``parity_backend() -> BackendHarness``. A module that is not
# merged yet is skipped by the parity test (reported as such), never silently dropped. Add yours here.
BACKEND_MODULES: tuple[tuple[str, str], ...] = (
    ("erpnext", "agentic_os.integration.providers.erpnext_accounting"),
    ("quickbooks", "agentic_os.integration.providers.quickbooks"),
    ("xero", "agentic_os.integration.providers.xero"),
    ("business-central", "agentic_os.integration.providers.business_central"),
    ("reference-ledger", "agentic_os.integration.accounting_reference"),
)


def register_backend(harness: BackendHarness) -> BackendHarness:
    ACCOUNTING_BACKENDS[harness.name] = harness
    return harness


def load_backends() -> "tuple[dict[str, BackendHarness], dict[str, str]]":
    """Import every known backend module. Returns (available, skipped{name: reason})."""
    import importlib
    out: dict[str, BackendHarness] = {}
    skipped: dict[str, str] = {}
    for name, mod in BACKEND_MODULES:
        try:
            m = importlib.import_module(mod)
        except ModuleNotFoundError as e:
            skipped[name] = f"module {mod} not present ({e.name})"
            continue
        factory: Optional[Callable[[], BackendHarness]] = getattr(m, "parity_backend", None)
        if factory is None:
            skipped[name] = f"{mod} has no parity_backend()"
            continue
        try:
            out[name] = factory()
        except ImportError as e:               # e.g. the app package a backend posts through is not importable
            skipped[name] = f"{mod}.parity_backend() unavailable ({e})"
    return out, skipped
