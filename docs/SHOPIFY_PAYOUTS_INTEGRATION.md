# Shopify (read-only): payouts and balance transactions for reconciliation

Scope: **read-only** payout and balance-transaction detail so a storefront payout can be reconciled against the processor
and the ledger. Nothing in this integration can refund, cancel, edit, tag or delete anything.

## Status: contract-tested against SYNTHETIC fixtures. Nothing is live-verified, and the payout paths cannot be verified on a free store.

| Piece | Where | Contract-tested (synthetic) | Live-verified |
|---|---|---|---|
| Shared normaliser, GraphQL client (cost-based throttling, retries, cursor pagination), read-only guard | `agentic_os/integration/providers/shopify_payments_core.py` = `redevops_connectors/providers/shopify_payments_core.py` (byte-identical, sha256-pinned in both repos) | yes | no |
| Connector adapter `ShopifyAdapter` (`billing.payout.read`, `billing.balance_transaction.list`, `billing.dispute.read`), `ShopifyOAuthFlow`, `verify_callback`, setup guide | redevops-connectors, branch `feat/shopify-connector` | yes (`tests/test_shopify_adapter.py`) | no |
| IntegrationProvider `ShopifyPayoutsProvider` mapping payouts into the engine's `BalanceTxn` shape | `agentic_os/integration/providers/shopify_payouts.py` | yes (`tests/test_integration_shopify_payouts.py`), end to end through `run_payout_reconciliation` into every registered accounting backend (reference ledger, ERPNext fake) | no |
| Capability rows | `connector_capabilities.yaml` (`status: VERIFIED, verification: contract, live_verification: NOT_VERIFIED`) | `tests/test_shopify_registry.py` | none |
| Provider data-use policy | `provider_data_use.yaml` (`shopify`) | `tests/test_provider_data_use.py`, `tests/test_shopify_registry.py` | n/a (UNREVIEWED by counsel) |

`VERIFIED / contract` means the code honours the documented request and response shapes against fixtures that this repository wrote from
Shopify's reference pages. It does **not** mean Shopify behaves that way today. `live_verification` is a separate key and stays
`NOT_VERIFIED` until the runbook below has been run and recorded date, API version and store kind beside it.

## Which Shopify environments can produce payouts?

| Environment | Orders / refunds | Balance transactions | Payouts |
|---|---|---|---|
| Free development store, Bogus Gateway | yes (test orders, refunds) | no Shopify Payments, so none | **no** |
| Development store with Shopify Payments in test mode | Shopify's test-mode page says test mode "requires a paid Shopify plan" and that Payments setup must be complete first; dev-store eligibility is not stated | a 2024 community report shows test charges listed with `payout_status: pending`, `payout_id: null` (one user, not official); the schema has a `test` boolean on every balance transaction | **no.** Shopify staff, 2025-11-28: "this is not possible with Development Stores, as Payouts are generated specifically for live Shopify Payment transactions"; payouts "cannot be manually created or simulated"; Shopify said it "can't guarantee when or if" fake payouts will be added |
| Paid store, Shopify Payments live, test mode on | yes | possibly test-flagged, unconfirmed | no: Shopify's help page says simulated transactions "don't display in your payouts or sales reports" |
| A real merchant store with live Shopify Payments transactions | yes | yes | **yes. This is the only place a payout exists** |

Honest conclusion: **payout logic can only be fixture-tested until a real merchant store (a merchant who consents)
grants read access.** No partner test environment that generates payouts is documented. What a free development store *can* verify live is
the plumbing, not the money: the OAuth authorization-code flow (consent URL, signed callback, token exchange, expiring-token refresh), the
GraphQL transport and the cost/throttle fields on a real endpoint, what `shopifyPaymentsAccount` returns (null, empty, or ACCESS_DENIED) when
no Payments account exists, and that the app can only read. `connect()` reports that situation in words instead of failing.

Sources: https://help.shopify.com/en/manual/payments/shopify-payments/testing-shopify-payments ·
https://community.shopify.dev/t/how-can-i-set-up-a-dev-store-to-generate-payouts/26476 ·
https://community.shopify.com/t/simulating-payouts-in-a-shopify-development-store/289086 (read 2026-12-12).

## What is read (Admin GraphQL 2026-10, from the reference pages; nothing observed on a store)

* `shopifyPaymentsAccount.payouts(first, after, query, sortKey, reverse)` and `node(id:)` on `ShopifyPaymentsPayout`: `id`, `legacyResourceId`,
  `issuedAt`, `status` (`PAID`, `SCHEDULED`, `FAILED`, `CANCELED`; `IN_TRANSIT` deprecated), `transactionType` (deposit or withdrawal), `net`,
  and `summary` (`chargesFee/Gross`, `refundsFee/FeeGross`, `adjustmentsFee/Gross`, `reservedFundsFee/Gross`).
* `shopifyPaymentsAccount.balanceTransactions(first, after, query, hideTransfers)`: `type` (one of ~100 `ShopifyPaymentsTransactionType` values),
  `amount`, `fee`, `net` (each `MoneyV2`: decimal **string** + currency), `transactionDate`, `test`, `sourceId`, `sourceOrderTransactionId`,
  `sourceType`, `adjustmentReason`, `associatedOrder { id name }`, `associatedPayout { id status }`. The payout filter is the `payments_transfer_id`
  query term; every returned node is re-checked against the payout id, so an ignored filter is an error rather than foreign lines.
* `shopifyPaymentsAccount.disputes`: `id`, `amount`, `status`, `type`, `initiatedAt`, `finalizedOn`, `evidenceDueBy`, `reasonDetails`. The dispute's
  `order` field is not requested (it would need `read_orders`).

### Scopes (exact names from https://shopify.dev/docs/api/usage/access-scopes)

| Scope | Why | Requested |
|---|---|---|
| `read_shopify_payments_payouts` | `ShopifyPaymentsPayout`, `ShopifyPaymentsBalanceTransaction` | yes |
| `read_shopify_payments_accounts` | `ShopifyPaymentsAccount` root (also accepted: `read_shopify_payments`, which the scopes table marks "Shopify approval required") | yes |
| `read_shopify_payments_disputes` | `ShopifyPaymentsDispute` | optional |
| `read_orders` / `read_all_orders` (60-day window otherwise) | not needed: the order name comes from `associatedOrder` | **no** |
| any `write_*` | never | **no** (`shopify_oauth_config` refuses a non-`read_` scope; a test asserts it) |

Also required (reference pages): the authorising staff member needs the `view_payouts` permission. **UNCONFIRMED** until a live merchant store:
whether `_payouts` + `_accounts` alone reach the account root, and whether Shopify's review is triggered by these scopes.

### Rate limits and pagination

Cost-based (https://shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits): restore rate / bucket 100 / 2,000 (standard), 200 / 4,000
(advanced), 1,000 / 20,000 (Plus); single query max 1,000 points (`MAX_COST_EXCEEDED`); `THROTTLED` as an error code; "recommended backoff time is
one second". The client reads `extensions.cost.throttleStatus` after every answer, waits `(estimated cost - currentlyAvailable) / restoreRate`
(capped at 30 s) before a request the bucket cannot pay for, retries `THROTTLED`, 429, 5xx and no-response with a bounded backoff, and halves the
page size on `MAX_COST_EXCEEDED`. Page sizes (50 balance transactions, 25 payouts) are estimates from the documented cost rules, not measured.
Pagination follows `pageInfo` to the end and **refuses to return a partial list** (`partial_success`); a cursor that does not advance is an error.
Money is integer minor units with the currency's exponent (0 for JPY, 3 for KWD); a third decimal is refused, never rounded.

## The workflow (what is complete)

    Shopify payout spo_<id>  ->  lines (charge / fee / refund / dispute / adjustment / unknown)  ->  engine rebuilds net == payout == bank deposit
        ->  ONE balanced clearing entry (policy v1) posted to an accounting backend with approval  ->  read back from the ledger, idempotent re-run

`ShopifyPayoutsProvider` is a drop-in for the processor leg of `run_payout_reconciliation`; the test posts the synthetic payout into the
reference ledger and the ERPNext fake through the same parity harness the Stripe payout uses and gets the same entry shape (bank debit 389.01,
five fee lines, refund settlement against the refunded order's invoice, dispute as an open `dispute_hold` item, clearing credit 510.00).
The independent leg is Shopify's own payout `summary` (`summary_check`: charges gross and charge fees against the lines, as magnitudes because the
sign convention is unconfirmed); a mismatch is reported beside the lines.

Fails closed (all tested): a Shopify type this connector does not understand (reserves and releases, holds, lending, shipping labels, Collective,
markets, ...) and any line that does not rebuild to its own `net` become `unknown`, which the engine treats as a variance and will not post; a
withdrawal or failed/canceled payout is refused, never itemised as empty; a shop with no Payments account is `no_payments_account`, not an empty payout.

### Gaps

* **Order to invoice.** A refund or dispute can only be settled against a ledger document if the caller supplies `invoice_refs` (order name such as
  `#1002`, source id or balance-transaction id to the ledger's invoice number). Without it the accounting contract refuses the refund line.
  A real deployment needs an order/invoice sync; this work does not build one (it would need `read_orders`).
* **Refunds spanning payouts, FX, reserves.** A refund whose original charge sits in an earlier payout still arrives as a refund line in this one
  and settles against the invoice by the supplied link; no cross-payout matching exists. A multi-currency payout is refused. Reserve movements are
  `unknown` lines (a variance), not a modelled reserve split.
* **Hosted Connect.** `hosted_oauth.KNOWN_OAUTH` holds one static authorize/token URL per provider; Shopify's are per shop
  (`https://<shop>.myshopify.com/admin/oauth/...`) and the callback carries `shop` and an `hmac`. The connector ships `shopify_oauth_config(shop=...)`,
  `ShopifyOAuthFlow` (expiring offline token, comma-separated scopes) and `verify_callback`; plugging them into `HostedConnect` needs a `shop`
  parameter on `start()` and the callback's full query passed to `complete()`. Not changed here. `connect_plan` already lists shopify as `oauth`;
  `live.py` offers the adapter only when the installed connectors package ships it.
* **Custom app token.** Single-merchant use: store `{"access_token", "shop"}` behind a CredentialRef (or `SHOPIFY_ACCESS_TOKEN` and `SHOPIFY_SHOP`).
  Fetching a token with the client-credentials grant (24-hour tokens, same-organisation stores only) is not implemented; its endpoint is not stated on
  the page that was read.
* The engine's obligation still carries the trigger name `stripe.payout.reconciled` (existing, processor-neutral otherwise).

## Public app review versus a custom app for one merchant

* Legacy admin-created custom apps can no longer be created (since 2026-01-01; https://shopify.dev/changelog/posts/legacy-custom-apps-can-t-be-created-after-january-1-2026.md).
  A single-merchant app is now created in the Dev Dashboard with **custom distribution** (an install link for that merchant's store). Per forum
  replies (secondary, UNCONFIRMED against Shopify's distribution page) custom distribution does not go through App Store review.
* The client-credentials grant works only for stores in the **same organisation** as the app (https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens/client-credentials-grant); a client's store needs the authorization-code grant.
* A public/App Store app is reviewed (a May 2026 forum post reports a months-long queue: one developer's report); public apps need a separate approval to use
  **protected customer data**. This integration reads no customers or orders, so it should not need it (UNCONFIRMED: the roadmap's note that new custom
  apps from 2026-12-10 must enable protected-data levels was a search extract; whether payout reads count is open).
* API Terms: a Custom App may not be made available to more than one Merchant, and Shopify may limit requests and the number of merchants served.
  Serving more than one merchant therefore means a public app and its review.
* Wide-scope community Shopify MCP servers (for example `geli2001/shopify-mcp`: cancel, refund, mark paid, delete tools) are **not used**. Shopify's own
  `@shopify/dev-mcp` is a docs/schema server with no store data and reports usage unless opted out; also not used.

## Data-use policy (declared in `provider_data_use.yaml`, `shopify`)

From the Shopify API License and Terms of Use (updated 2026-10-07) and the Partner Program Agreement (2026-02-27), as read in internal research notes (section numbers
partly lost in text extraction):

| Dimension | Value | Basis |
|---|---|---|
| model training / fine-tuning | PROHIBITED (CONFIRMED) | API Terms s.2, PPA §9.15: no use of API data, "including any anonymous, aggregate, or derived forms", to create, train, fine tune or *improve* any AI/ML system without Shopify's or the Merchant's prior written consent |
| cross-customer learning | PROHIBITED (CONFIRMED) | s.6 transfer of "anonymous, aggregate or derived data" to a third party or another Application; s.2 |
| runtime adaptive learning, derived/aggregated use, inference with an external model, disclosure to a model provider | UNKNOWN (denied) | "improve ... technologies" is wider than "train"; the FAQ is silent on inference; s.6 third-party clause; the open community thread |
| retention | RESTRICTED, session at most, and **transient** for all three capabilities | s.6: not store or copy Merchant Data beyond what the service needs; delete within 30 days of uninstall |
| operational use | RESTRICTED: customer-authorised connection, application purpose only | s.6; one merchant per Custom App |

Consequences in code: fixtures are synthetic and labelled (the gate exempts synthetic data and says so); the provider keeps provider data in memory
for the call and writes nothing to disk (tested); the gate denies model egress, learning of every kind and any persistent copy for every Shopify
capability, and denies *invoke* until the agent-registration question is settled (UNKNOWN, as for every other seeded provider). Nothing is
legal advice; all entries are `UNREVIEWED`.

## Live-verification runbook (nothing below has been run)

Credentials are set in the shell session that runs the check (from a secret store), never typed into a chat, a commit or a shell history.

1. **Free development store (plumbing only).** Dev Dashboard: create an app, request exactly `read_shopify_payments_payouts` and
   `read_shopify_payments_accounts` (no orders, no customers), set the redirect URI, install on the dev store. Run the authorization-code flow
   (`shopify_oauth_config`, `ShopifyOAuthFlow`, `verify_callback`) or install the app and copy its Admin API token. Run `ShopifyAdapter.connect`:
   record what `shopifyPaymentsAccount` returns (null, ACCESS_DENIED, or an account). Record the `extensions.cost` fields the real endpoint sends.
   Expected: connected, no payments account, no payouts. This proves OAuth, transport and the read-only boundary, nothing about payouts.
2. **Optional, costs a paid plan.** A store with Shopify Payments set up and test mode on: place test orders and a partial refund, read
   `balanceTransactions`. This could confirm the field shapes, the sign of `fee` on charges and refunds, and the `test` flag, but yields no payout.
3. **Real merchant store, read-only, with the merchant's consent** (a merchant who consents; staff member with `view_payouts`):
   `read_object("payout", "spo_<id>")` for a PAID deposit; `search_objects("balance_transaction", {"payout": ...})`. Confirm the UNCONFIRMED items:
   `node(id:)` resolves a payout; `payments_transfer_id` equals the payout's legacy id; `hideTransfers` removes the payout's own transfer;
   `fee` signs and `net == amount - fee` hold for charges, refunds, dispute withdrawals and chargeback fees; `summary` signs; the two scopes
   suffice; the measured query costs against the page sizes; a payout with more than 50 lines paginates. Compare totals to the dashboard payout page.
4. Only then move a row's `live_verification` from `NOT_VERIFIED`, with the date, API version and store kind recorded beside it.

## Open items

1. Step 3 needs a real merchant store and that merchant's written consent for read access; no payout logic can be live-verified without one.
2. Create the Dev Dashboard app (custom distribution if single-merchant) and run step 1 on a free dev store.
3. The data-use entries are `UNREVIEWED` by counsel and stay denied until reviewed: inference to an external model, adaptive learning, the form of
   merchant consent, and whether payout reads need protected-data review are unresolved. Agent-registration status is UNKNOWN. No consent wording
   for any learning use exists.
