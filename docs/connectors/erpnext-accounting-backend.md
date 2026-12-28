# ERPNext as an accounting backend (payout reconciliation)

**Status:** fixture-tested only. Every test runs against `agentic_os/integration/providers/erpnext_fake.py`, a stateful
stand-in written from the documented Frappe REST shape and the calls `apps/books/core.py` already makes. It has never been
compared with a real ERPNext, and no real ERPNext (or real data) was contacted. Field names, the child-table query for
payments and the Journal Entry row fields are unconfirmed against a live site. No local throwaway ERPNext container was
used: standing one up needs a Frappe bench and site setup that is not secret-free to automate here.

ERPNext is the **second supported accounting backend**, alongside QuickBooks Online (built separately). It is not a
substitute for QuickBooks. Both run the same `run_payout_reconciliation` core against the same contract
(`agentic_os/integration/accounting_contract.py`) and the same assertions (`tests/test_payout_reconciliation_parity.py`).

## What it does

| Contract need | ERPNext |
|---|---|
| read invoices | `Sales Invoice` by name (the business document number); `outstanding` is net of credit notes |
| read payments | `Payment Entry Reference` rows allocated to the invoice, parent submitted |
| read deposits | `Bank Transaction` with `reference_number` = payout id, submitted |
| post the clearing entry | **only** through `books.post_payment_entry` (`apps/books`), one Journal Entry |
| read back | the stored Journal Entry, found by its `[je:<id>]` tag, rows mapped back to roles |
| open item | the dispute hold is a debit on the configured "disputed funds held" asset account |
| idempotent re-run | key token + request hash in the Journal Entry remark; same request returns the existing entry |

`books.post_payment_entry` is approval-gated in core (without `_approval` it stages and does not even look anything up),
refuses an account mapping that would put revenue or a refund/dispute expense through the entry, retains a draft if the
submit fails, and reports `payment_entry_posted` only when the submitted document reads back with exactly the requested
lines. Reversal is the existing approval-gated `books.reverse_entry` (cancels the Journal Entry).

## Configuration to supply (nothing is stored in the repository)

`BOOKS_PAYOUT_ACCOUNTS` in the books app settings: a JSON object mapping the six roles to this company's account names,
for example `{"bank": ..., "processor_clearing": ..., "processor_fees": ..., "refund_settlement": ..., "dispute_hold": ...,
"adjustment": ...}`. The mapping is configuration only; a request cannot choose accounts. `refund_settlement` must be the
Receivable account the credit notes sit on.

## Accounting policy (needs review by a competent accountant; this is not accounting advice)

The policy is written once in `accounting_contract.py` and is identical for every backend.

1. Invoices are revenue when issued. Customer receipts through the processor (Dr processor clearing / Cr receivables)
   are outside the payout entry.
2. Payout entry: Dr bank (net payout), Dr processor fees (expense), Dr refund settlement, Dr dispute hold; Cr processor
   clearing (gross charges). Sample: Dr 9,240.70 + 329.30 + 250.00 + 180.00 = Cr 10,000.00.
3. Refund: the revenue reduction is recognised once, by the credit note raised against invoice B before the payout. The
   payout entry only settles that credit (invoice B goes from -250.00 to 0.00). It never debits revenue or an expense. A
   refund without an invoice reference is refused rather than guessed.
4. Dispute hold: funds the processor withheld pending the outcome, held as an asset (open item) referencing invoice C.
   It is not a write-off or bad debt and invoice C stays paid. Resolving the dispute is a separate later entry.
5. The payout is reconciled separately from resolving the dispute.
6. Processor adjustments post to a suspense account for review.

Questions for the accountant: the account type for the dispute hold; whether the refund settlement should use the
receivable account or a customer-credit liability; fee expense timing; tax effects (none modelled).

## Plugging in another backend

Expose `parity_backend() -> BackendHarness` in a module listed in `accounting_contract.BACKEND_MODULES`
(QuickBooks: `agentic_os.integration.providers.quickbooks`). The suite reports a missing backend as skipped with the
reason.

## Not verified

Against a real ERPNext: field names, the `parent=` child-table query, Receivable-account party rules, rounding on
multi-line entries, permission failures, rate limits. Live verification needs a throwaway ERPNext site with a test API
user supplied by the operator, run through the same parity assertions.
