# Xero integration (accounting firms): reconciliation-ready postings with a human confirmation step

**Status: FIXTURE-VERIFIED ONLY.** Everything below was tested against synthetic fixtures and a stateful fake of Xero's documented
protocol. No Xero organisation, not even the Demo Company, has been contacted. "Live-verified" is claimed nowhere.

## 1. The reconciliation limitation: verdict and evidence (checked 2026-12-12)

**Verdict: CONFIRMED, with one nuance.** Xero's Accounting API cannot reconcile a bank statement line, cannot match a transaction to a
statement line, and does not expose unreconciled statement lines. So this integration does **not** attempt automated reconciliation and
does **not** automate Xero's reconcile screen.

The nuance, which changes the design: `IsReconciled` is **not** strictly read-only. Xero's spec describes it on a **Payment** as "a boolean
indicating whether you would like the payment to be created as reconciled when using PUT", and Xero's docs describe it for bank
transactions as a flag conversion apps can set when no matching statement line exists. Using it would mark an entry reconciled with no bank
line behind it, which defeats the control, so `xero_core.refuse_forbidden` rejects any outbound body that carries it, and a test proves the
fake (which honours it, like Xero) would otherwise have accepted it.

| Check | Finding | Source (read 2026-12-12) |
|---|---|---|
| BankTransactions `IsReconciled` | Present on the schema ("Boolean to show if transaction is reconciled"); no reconcile/match operation exists on any BankTransactions path | Xero-OpenAPI `xero_accounting.yaml` v21.0.0, repo HEAD 2026-12-03: https://github.com/XeroAPI/Xero-OpenAPI/blob/master/xero_accounting.yaml |
| Payments `IsReconciled` | Settable on PUT ("created as reconciled"); not a statement-line match | same file, `Payment` schema |
| BatchPayments `IsReconciled` | `readOnly: true` | same file, `BatchPayment` schema |
| Statement lines / reconciliation endpoints in the Accounting API | None. The only paths with "Bank" are `/BankTransactions`, `/BankTransfers`, `/BatchPayments`, `/Reports/BankSummary` | same file (`grep '^  /'`) |
| Finance API | `/BankStatementsPlus/statements` and `/CashValidation` are GET-only, scopes `finance.bankstatementsplus.read` / `finance.cashvalidation.read`, described as "for lenders"; all 8 operations are reads | https://github.com/XeroAPI/Xero-OpenAPI/blob/master/xero-finance.yaml |
| Bank Feeds API | Writes statements/feed connections for financial institutions with a Xero partnership; no reconcile call; not usable by us | https://xeroapi.github.io/xero-node/bankfeeds/index.html (third-party listings of it say partnership-only; UNCONFIRMED on a Xero page) |
| Xero's own position | "we will not be adding the ability to reconcile bank statement lines via the API or to expose unreconciled bank statement data via the public API" | https://xero.uservoice.com/forums/5528-xero-api/suggestions/2884040-reconcile-via-the-api (Xero-staffed forum; via search extract) |
| Xero MCP server tool list | 51 commands in the README list (2026-12-12); reads and creates for accounts, contacts, credit notes, invoices, manual journals, payments, bank transactions, quotes, items, tracking, payroll; **no reconciliation tool** | https://raw.githubusercontent.com/XeroAPI/xero-mcp-server/HEAD/README.md |
| Developer terms cl. 29 | bans automated tools "that simulate user actions" against Xero systems without explicit authorisation | https://developer.xero.com/xero-developer-platform-terms-conditions (read 2026-12-12) |

Limits of this verification: `developer.xero.com` documentation pages are a JavaScript shell that a plain fetch returns empty, so the
narrative pages for BankTransactions, Bank Statements and Idempotency could not be read directly; the spec files in Xero's own GitHub repo
were read instead, and the rate-limit page (https://developer.xero.com/faq/limits) was read directly. Statements attributed to a Xero page
via a search extract are marked as such.

## 2. What is built instead

| Step | Who | What |
|---|---|---|
| 1 | software | Rebuild the payout from the processor, compare with the bank file the accountant supplied (Xero cannot serve statement lines), refuse on any variance |
| 2 | software + approval | Post **one balanced RECEIVE bank transaction** (net payout = the bank-feed amount; credits clearing; debits fees, refund settlement, dispute hold) after an approval that covers exactly those lines on exactly those accounts; `Idempotency-Key` + deterministic `Reference` |
| 3 | software | Independent read-back: fresh GET by id, line-by-line comparison, total = sum of lines, balanced, status AUTHORISED, **not** reconciled, and a second path (fresh list by Reference) finds exactly that one transaction |
| 4 | **person** | In Xero: Accounting > Bank accounts > Reconcile > Find & Match, confirm the statement line against the posted entry |
| 5 | software (read only) | `reconciliation_status` / `confirm_human_reconciliation`: reports `reconciled_in_xero` only when Xero's `IsReconciled` is true. A person's say-so without it stays `awaiting_human_reconciliation` (`attestation_unverified`). The API cannot say who reconciled or against which line |

Why a bank transaction and not the manual journal the other backends use: Xero's reconcile screen offers bank transactions and payments
for matching; a journal line on a bank account is not matchable. The accounting contract's roles, sides, amounts and read-back are the same.

Other approval-gated, idempotent, read-back writes: `accounting.payment.create` (AUTHORISED invoice, from a bank account),
`accounting.manual_journal.create` (non-bank accounts only), `accounting.credit_note.create`. There is no update, delete, void, write-off or
reconcile path.

## 3. Conformance to `accounting_contract.py` (parity suite, 10 tests, all pass on the fake) and where Xero cannot

- Conforms: R1 exact entry, R2 balanced (computed from lines read back), R3 independent read-back, R3b, R4 dispute stays an open ASSET,
  R5 only fees touch the P&L, R6/R6b idempotence and unlinked-refund refusal, R7 nothing posted unless the payout reconciles.
- Does not conform, by necessity: **`deposit`** is not served (statement lines are not in the API): it comes from an injected
  `deposit_source` (the accountant's bank file) and refuses loudly without one. **`journal_entry`** is a bank transaction. Every posted
  object stays `awaiting_human_reconciliation`; the Obligation engine's "satisfied" means "posted, balanced, read back", not "reconciled".
- Zero-net payouts are refused (Xero will not take a zero bank transaction). Bank-transaction lines cannot use Xero system accounts
  (Accounts Receivable etc.), so the six role accounts must be ordinary accounts; `validate_accounts` checks them against the live chart
  before any write.

## 4. OAuth, tenancy, limits

- Authorization code, scopes in `xero_core.SCOPES_READ / SCOPES_WRITE` (`offline_access` for the refresh token; granular `accounting.*`
  scopes, which apps created on/after 2026-03-02 must use). Token endpoint `https://identity.xero.com/connect/token` with HTTP Basic client
  auth. Access tokens last 30 minutes; **refresh tokens rotate** (the new one is persisted before the access token is used; a failed persist
  is loud and retried first; nothing prints a token). Tenant id from `GET https://api.xero.com/connections`; every call carries `xero-tenant-id`.
  An accounting firm authorises many organisations: one credential, one tenant id per client. **Custom Connections** (client credentials,
  one organisation, no consent screen) exist and are not required.
- Rate limits (https://developer.xero.com/faq/limits): 5 concurrent, 60/min and 1,000 (free) or 5,000 (paid)/day per organisation, 10,000/min per
  app; `429` + `Retry-After`; `X-DayLimit-Remaining`, `X-MinLimit-Remaining`, `X-AppMinLimit-Remaining` are recorded. A minute-limit 429 waits
  `Retry-After` (up to 65 s, else it is returned to the caller), a day-limit 429 stops and later calls make no network request, and a 429 on a
  write is retried with the **same** `Idempotency-Key`. Our read-back roughly doubles calls per write: size the plan (Core: 5,000/day) accordingly.
- Provider data-use policy: Xero is declared in `provider_data_use.yaml` (see `PROVIDER_DATA_USE_POLICY.md`): cl. 7(b)(i) training ban,
  7(b)(ii) third-party passthrough consent, cl. 8 approved use case, cl. 12/29 aggregation. **Never** use Xero API data to train, fine-tune,
  adapt or enhance any model; keep test fixtures synthetic; do not send API Data to an LLM provider until 7(b)(ii) has been resolved on legal review.
  Clause 10: no mention of Xero or use of its brand in promotion without Xero's written agreement. Clause 8: get the use case approved.

## 5. To verify on the Demo Company (needs Demo Company access; nothing below has been run)

1. A RECEIVE bank transaction with **negative line items** (fees, refunds, dispute hold) and a positive total is accepted, and the bank-feed
   line then shows it in Find & Match. If Xero rejects negative lines, the fallback is a settlement invoice plus a payment, not a journal.
2. `where=Reference=="..."` is honoured on BankTransactions, Payments and CreditNotes (else the lookups degrade to client-side filtering).
3. `Idempotency-Key` replay returns the original response and its validity window (the key is derived from the content hash).
4. The granular scope names (`accounting.banktransactions`, `accounting.settings.read`, ...) are accepted on the consent screen; whether
   the chart of accounts needs `accounting.settings.read`.
5. Which `Type` values the role accounts must have to be accepted on a bank-transaction line.
6. The `Contact` requirement on RECEIVE (we pass `XERO_CONTACT_ID` when set, omit it otherwise).
7. Whether the Demo Company can be used with the account's app tier and whether its data resets (reportedly after 28 days; UNCONFIRMED).

## 6. Runbook (when Demo Company access is available)

1. https://developer.xero.com/app/manage: create an app (authorization code flow), redirect URI `http://localhost:<port>/callback`. Request
   the scopes in `SCOPES_WRITE`. Core tier covers up to 50 connected organisations; certification is not required below Plus.
2. Put the client id and secret where your secret broker keeps them (never in a file in this repo); connect through the loopback
   flow in redevops-connectors (`XeroOAuthFlow`); it stores the rotating refresh token and the tenant id.
3. Switch to the Demo Company in Xero; create six ordinary accounts (clearing, fees, refund settlement, dispute hold, suspense) and note
   the bank account's AccountID. Set `XERO_ACCOUNT_*`, `XERO_TENANT_ID`, `XERO_BASE_CURRENCY`.
4. Read-only smoke: `provider.health()`, list invoices, `validate_accounts`.
5. Write smoke with an explicit approval of the printed fingerprint: post one synthetic payout; confirm it appears under Reconcile > Find &
   Match; reconcile it by hand against a (demo) statement line; run `confirm_human_reconciliation` and see `reconciled_in_xero`.
6. Record the outcome per capability in the connector's `SetupState` (VERIFIED_READ / VERIFIED_WRITE); only then change any wording from
   "fixture-verified". Do not record the Demo Company's data as a fixture beyond what is synthetic.

## 7. Open items

Xero developer-app credentials and Demo Company access are needed for section 6 (never pasted into chat). Open: approval of the use case (cl. 8); Xero's
written agreement on cl. 10 before any promotional mention of Xero; whether an LLM vendor is a third party under 7(b)(ii) and the reach of "adapt or
enhance" on runtime adaptive learning (both `UNREVIEWED` by counsel, so the corresponding capabilities stay denied); the Core tier; and the commercial
terms at https://developer.xero.com/xero-developer-platform-commercial-terms, which have not been read.
