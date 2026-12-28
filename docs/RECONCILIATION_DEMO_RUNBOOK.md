# Reconciliation demo runbook: what the operator supplies, what each live check does, what to capture

**Status (2026-12-12): nothing below has been run.** Every provider here is contract-tested against synthetic fixtures and
fakes only: Stripe payouts, QuickBooks Online, ERPNext, the local Excel workbook. The offline parity suite
(`tests/test_payout_reconciliation_parity.py`) runs the identical `run_payout_reconciliation` core and assertions against the
reference ledger, ERPNext and QuickBooks; that proves each backend honours one contract, not that any real service behaves as
the fakes do. Detail per provider: `docs/STRIPE_QUICKBOOKS_INTEGRATION.md`, `docs/connectors/erpnext-accounting-backend.md`,
`docs/connectors/excel-workbook.md`. Credentials are never typed into a chat, a commit or shell history: set them in the shell
session that runs the checks, from a secret store. The accounting policy is the authors' proposal and needs an accountant's review.

The five steps below are the order of the walkthrough.

## Actual-sandbox demo (2026-12-13): Stripe's real test-sandbox figures

The walkthrough now runs on the figures Stripe's own test sandbox produced, not on the 9,240.70 reference set (that set stays as the
engine unit-test fixture, `deck_shaped_payout()`, and its tests are unchanged).

| Item | Amount (USD) |
|---|---|
| Payments | A 4,200.00 (fee 122.10), B 3,550.00 (fee 103.25), C1 2,070.00 (fee 60.33), C2 180.00 (fee 5.52, disputed) |
| Invoice C | 2,250.00 = C1 + C2 |
| Card fees / refund (on B, fee not returned) / dispute withdrawal / dispute fee | 291.20 / 250.00 / 180.00 / 15.00 |
| **Expected payout (unverified)** | **9,263.80** (discrepancy 736.20) |

**9,263.80 is the expected payout (unverified)** until an automatic payout `po_...` exists and has been read back from Stripe (funds mature
2026-12-20). Every output of the demo says so. The books are `SYN-INV-A` 4,200.00, `SYN-INV-B` 3,550.00, `SYN-INV-C` 2,250.00.

Where the pieces live: scenario `agentic_os/integration/stripe_sandbox_actual.py`; demo
`agentic_os/integration/experiments/payout_reconciliation_demo.py`; QuickBooks sandbox seeding
`agentic_os/integration/providers/quickbooks_seed.py`; connect step `agentic_os/integrations/quickbooks_connect.py`; tests
`tests/test_stripe_sandbox_actual_scenario.py`, `tests/test_quickbooks_connect.py`.

What is tested vs. verified:

| Piece | Status |
|---|---|
| Scenario, engine, all five backends (parity), Stripe provider mapping, workbook, demo, seeding tool, connect step | **fixture-tested** (synthetic fakes) |
| Stripe sandbox transactions (read-only listing) | read with the existing test key; **no payout exists yet, so no payout is live-verified** |
| QuickBooks sandbox | **live-verified only for what the connect and seeding runs below actually did**; see "Run log" in `docs/STRIPE_QUICKBOOKS_INTEGRATION.md` |
| Excel working paper | a local file written and re-read; LibreOffice recalculation reports `not_verified` when `soffice` is absent |

Run (fixture, nothing live):

    PYTHONPATH=$PWD:$PWD/apps python -m agentic_os.integration.experiments.payout_reconciliation_demo            # proposal, refusal, awaiting approval
    PYTHONPATH=$PWD:$PWD/apps python -m agentic_os.integration.experiments.payout_reconciliation_demo --approve <fingerprint>

The nine steps: evidence, proposal, refused-without-approval, human approval of the exact fingerprint, one write, **independent
read-back** (a fresh client reads the stored entry and compares it with the approved proposal), receipt, Excel working paper, re-run
writes nothing. `--mode live --payout-id po_... --invoice-refs refs.json` switches to the real providers (needs a payout and a key
the Stripe provider accepts; see the Stripe key finding in `docs/STRIPE_QUICKBOOKS_INTEGRATION.md`).

QuickBooks sandbox, in order (credentials from the secret store; the Intuit client pair may be named `INTUIT_CLIENT_ID` /
`INTUIT_CLIENT_SECRET`, accepted as aliases of `QUICKBOOKS_CLIENT_ID` / `QUICKBOOKS_CLIENT_SECRET`):

    python -m agentic_os.integrations.quickbooks_connect --print-redirect-uri     # register this exact URI in the Intuit developer portal
    python -m agentic_os.integrations.quickbooks_connect --create-accounts        # browser consent, CompanyInfo sandbox check, account roles
    python -m agentic_os.integration.providers.quickbooks_seed books              # dry run; add --apply to write (sandbox only)
    python -m agentic_os.integration.providers.quickbooks_seed deposit --payout-id po_... --payout-amount <verified amount>   # only with a real po_

The deposit is deliberately separate: it needs a payout id that has been read from Stripe. Posting both the deposit and the clearing
entry would count the bank amount twice; use the deposit as the bank-side record and review the clearing entry's bank line accordingly.

Verification runs before the payout exists (reads only; nothing is written to Stripe or the QuickBooks company):

    python -m agentic_os.integration.stripe_sandbox_readcheck                       # STRIPE_ALLOW_TEST_SECRET_KEY=1: livemode proof, then figures vs the seed
    python -m agentic_os.integration.experiments.excel_working_paper_check          # three-sheet workbook: governed save, read-back, recalculation, approved edits
    python -m agentic_os.integration.experiments.prepayout_workflow                 # all of it, every step labelled LIVE / LIVE-REFUSAL / HYBRID / FILE

QuickBooks token handling: concurrent refreshers are serialised and compare-and-swapped (`quickbooks_token_coord`). On the owner's Mac the
refresh token lives in Vault (`vibexgen/data/intuit-test`, AppRole `intuit-token-rotator`) and Vault is the configured default (the
non-secret `~/.config/redevops/quickbooks-sandbox-config.json` says so). Before any QuickBooks step: open the Vault tunnel so
`127.0.0.1:8200` answers, expect the macOS Keychain to ask twice (role id, secret id) per process, and click Allow, never Always Allow. If
the AppRole secret id has expired (about 30 days after issue), see "Unattended renewal" in `docs/STRIPE_QUICKBOOKS_INTEGRATION.md`. There is
no local token file any more; do not recreate one except for a first-time connect, then run `quickbooks_token_coord migrate --remove-local`.

Status tool: `~/Documents/Fundraising/_tooling/stripe_seed/seed_payout_scenario.py status` (read-only) prints "expected payout (unverified)"
and, only when an automatic payout exists and its itemised net equals the scenario, "verified payout: po_...".

## A. What the operator supplies, in order

| # | Item | Needed by | Notes |
|---|---|---|---|
| 1 | **Stripe test-mode account holding only the payout under test** (a fresh account or a sandbox) | steps 1-5 | Automatic payouts only (a manual payout cannot be itemised by `?payout=`). Everything created inside one payout window lands in that payout, so an otherwise empty account is how the net hits exactly 9,240.70. |
| 2 | **Restricted read-only key** (`rk_test_...`): read on Payouts and on Balance / balance transactions, nothing else | step 1 | Exact permission names to be confirmed in the dashboard. `export STRIPE_API_KEY=...`. A full `sk_` key is refused, except the explicit `STRIPE_ALLOW_TEST_SECRET_KEY=1` opt-in for an `sk_test_` key proven `livemode=false` by `/v1/balance` (see `docs/STRIPE_QUICKBOOKS_INTEGRATION.md`). |
| 3 | **Test activity in that account**: 81 charges (73 x 120.00, 6 x 110.00, 180.00, 400.00), a 250.00 partial refund of the 400.00 charge, a dispute on the 180.00 charge | step 1 | Card `4000000000000077` credits the available balance; `4000000000000259` yields the dispute (a 15.00 fee). Not yet tried; whether test mode yields exactly 329.30 in fees follows the account's pricing. Closest consistent alternative: any payout with gross - fees - refunds - dispute = net. |
| 4 | **Intuit developer app + sandbox company** (Accounting scope) | steps 2, 4, 5 | developer.intuit.com: app -> Keys & credentials (Development): client id and secret; add the redirect URI. Sandbox company: note the **realm id**. |
| 5 | **OAuth consent** in the sandbox company | step 2 | Either the Intuit OAuth 2.0 Playground (gives a refresh token and the realm id) or the hosted Connect in this app: it needs `QUICKBOOKS_CLIENT_ID` / `QUICKBOOKS_CLIENT_SECRET` in the deployment, then the Connect button; the redirect carries `realmId` and the hosted flow stores it. Intuit **rotates the refresh token on every refresh**; the provider persists the new one first (owner-only file at `QUICKBOOKS_TOKEN_STORE_PATH`) and never prints either. 100-day refresh-token life. |
| 6 | **QuickBooks account ids** (six different accounts): bank, clearing, fees, refund settlement, dispute hold (Other Current Asset), adjustment suspense | steps 4-5 | `QUICKBOOKS_ACCOUNT_BANK` `_CLEARING` `_FEES` `_REFUNDS` `_DISPUTE_HOLD` `_ADJUSTMENT`. |
| 7 | **Sandbox books seeded to match**: the invoices (DocNumbers) the charges, refund and dispute belong to; a credit memo for the refund tagged `redevops:credit-for=<DocNumber>;`; a bank deposit tagged `redevops:payout=<po_...>;` | steps 2, 4 | Plus the **invoice link**: a mapping of the Stripe charge / refund / dispute ids to those DocNumbers (`StripePayoutsProvider(invoice_refs=...)`). Stripe names no accounting document, so without it the refund is refused, not guessed. |
| 8 | **ERPNext throwaway site** (a Frappe bench that can be wiped) + API key/secret for a test user | steps 2, 4, 5 | `ERPNEXT_URL`, `ERPNEXT_API_KEY`, `ERPNEXT_API_SECRET`; `BOOKS_PAYOUT_ACCOUNTS` (JSON: the six roles -> this company's account names; `refund_settlement` must be the Receivable the credit notes sit on). Same invoices, credit note and bank transaction (`reference_number` = payout id) as in QuickBooks. |
| 9 | **Local `.xlsx` workbook directory** | step 3 | One allow-listed directory (the connector refuses anything outside it). Optional extra: `pip install -e ".[excel]"` (openpyxl). |
| 10 | **LibreOffice** (`soffice` on PATH) | step 3 | Used only for the independent calculation check. Without it the check reports `not_verified` with the reason; it never passes by default. |
| 11 | **Approver** who reviews the plan fingerprint before approving a write | step 4 | Run once with the default (denying) approval: the raised error names the fingerprint; approve that fingerprint only. |

## B. The five steps: what each does, what to log

Every step logs: UTC timestamp, the step's input identifiers (payout id, invoice numbers), **amounts as integer minor units and
as two-decimal strings**, the HTTP method + path + status of each provider call (never headers, never tokens), and the verdict.
Do not log or screen-record: API keys, client secrets, refresh or access tokens, the `Authorization` header, the contents of
the token file, or real customer data. A walkthrough or screen capture should show only synthetic or sandbox data.

| Step | What it does (live) | Log / capture as evidence |
|---|---|---|
| **1. Read the Stripe payout** | `StripePayoutsProvider.read_object("payout", po)` and `search_objects("balance_transaction", {"payout": po})`: GET-only, cursor pagination (`limit=100`), restricted key. Lines: charge / fee / refund / dispute / adjustment; anything unrecognised becomes an `unknown` line (fail-closed). | Payout id, status, automatic yes/no; page count and `has_more` values; line counts by type; totals gross / fees / refund / dispute / net as minor units; the check `gross - fees - refund - dispute == net`. Dashboard screenshot of the same payout for side-by-side. The request log shows only GETs. |
| **2. Read the accounting side and reconcile** | QuickBooks (and ERPNext, and the reference ledger) answer the same reads: invoice, payments for the invoice, the bank deposit for the payout. The engine compares deposit to net. | Per backend: deposit amount found vs payout net; variance (zero, or the exact figure); invoice outstanding before. A short-deposit run shows the exception raised and **no write attempted**. |
| **3. Build and check the working paper** | `excel_payout_workbook` writes the three-sheet workbook (Invoice Register, Payout Reconciliation, Exceptions & Close) under the allow-listed directory; every derived figure is a formula. `workbook.verify_calculation` recalculates in LibreOffice on a temporary copy and compares cell by cell with an exact `Decimal` computation done outside the workbook. | The write report (formula cells preserved; cached values absent until recalculated), the calculation-check status per sheet (`verified` / `mismatch` / `not_verified`) and the LibreOffice version string; the `.bak-<utc>-<hash>` backup name; the file hash before and after. A `not_verified` (no `soffice`) is shown as such, not hidden. |
| **4. Approve and post the clearing entry** | The plan: Dr bank (net), Dr fees, Dr refund settlement (naming its invoice), Dr dispute hold (open asset item, not a write-off), Cr clearing (gross). Without an approval nothing is posted (QuickBooks raises, ERPNext stages). With an approval bound to the fingerprint: QuickBooks POST with `requestid` and a deterministic DocNumber `RDO-<hash>`; ERPNext through `books.post_payment_entry`. | The plan lines (account role, side, amount, invoice, source id) and the fingerprint; the approval decision and who gave it; the HTTP calls (POST path, status, `requestid` value); then the unapproved attempt's refusal shown first. |
| **5. Read back and discharge** | The entry is read back by **querying it** (not from the write reply) and compared line by line; a second run finds its own entry and writes nothing; the obligation is discharged or an exception raised. | The read-back lines vs the plan (equal / differs); `created: true` then `created: false` on the re-run with exactly one entry in each ledger; invoice B outstanding before and after (-250.00 to 0.00); invoice C unchanged (the dispute stays an open item); the parity suite result for the three backends; the same entry opened in the QuickBooks UI and in ERPNext. |

## C. Live-verification checks that need an answer from the real service

These are what the offline suite cannot tell us; each result is recorded beside the capability row with date, API version and
account used, and only then may a row move from `VERIFIED/contract` to a live status:

1. Stripe: the restricted key's exact permission set suffices; a manual payout is refused; pagination over more than 100 lines.
2. QuickBooks: is `DocNumber` honoured on a JournalEntry (depends on the company's "custom transaction numbers" setting); does a
   replayed `requestid` return the original; are the three conventions (deposit tag, credit-memo tag, derived outstanding) readable.
3. QuickBooks OAuth: a real refresh rotates the token and the new one is persisted before use; `realmId` arrives on the redirect;
   the hosted Connect stores it.
4. ERPNext: field names, the child-table query for payments, Receivable-account party rules, rounding, permission failures.
5. Excel: LibreOffice recalculation matches the exact computation; the original file is untouched by the check.

## D. Commands

Offline (no network), from the repository root:

    PYTHONPATH=$PWD:$PWD/apps python -m pytest -p no:cacheprovider tests/test_payout_reconciliation_parity.py \
      tests/test_integration_quickbooks.py tests/test_integration_stripe_payouts.py tests/test_erpnext_accounting_backend.py \
      tests/test_excel_workbook_connector.py tests/test_stripe_qbo_live_wiring.py tests/test_reconciliation_provider_policy.py -q

Live providers for the engine: `agentic_os.integrations.live.live_reconciliation_providers(approval=..., invoice_refs=...)`
returns `(stripe, quickbooks)` from the environment (`STRIPE_API_KEY`, `QUICKBOOKS_*`); the approval default denies everything.
The connectors adapter factory registers the QuickBooks adapter when the installed `redevops-connectors` release has it.

## E. Data handling

Providers hold no provider data on disk; the only file written is the QuickBooks token record (0600 in a 0700 directory). Test
fixtures are synthetic. Intuit's newer terms are reported to bar training or fine-tuning on Intuit data (unconfirmed) and Stripe
Output Data may not train look-alike models: nothing captured during a walkthrough may enter any dataset that could feed learning. Each
provider's capabilities resolve in `provider_data_use.yaml` (all `UNREVIEWED`; training denied or unknown); counsel reads the
live terms before any value changes.
