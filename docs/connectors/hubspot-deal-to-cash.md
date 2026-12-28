# HubSpot deal-to-cash: runbook

Status: **FIRST LIVE PASS, 2026-12-12, against one HubSpot developer TEST account only (account type DEVELOPER_TEST). Nothing has been run
against a customer tenant or the production portal.** The tests' payloads are still synthetic, hand-written from the public API reference
(`fixtures/hubspot/manifest.json` in redevops-connectors says so). `connector_capabilities.yaml` no longer has a single `live` flag: each row carries
five independent fields (`live_verification`, `minimum_scope_qualification`, `oauth_qualification`, `commercial_eligibility`, `availability`; see
`INTEGRATION_NOTES.md`). Ten rows are `live_verification: VERIFIED` on the test account with recorded evidence; every row is `commercial_eligibility:
UNKNOWN`, `minimum_scope_qualification: NOT_QUALIFIED` and `oauth_qualification: NOT_QUALIFIED`. Evidence (date, endpoint, status; no record content,
no token): [`hubspot-live-evidence-2026-12-12.md`](hubspot-live-evidence-2026-12-12.md). A second pass the same day seeded unpaid, partially paid, paid
and overdue invoices, read them back independently, and added a durable write journal so duplicate suppression survives an executor restart
(sections 5, 6 and 8). Authorization terms are in [`hubspot-authorization-terms.md`](hubspot-authorization-terms.md).

## 1. What the Mission does

Closed-won deal -> invoice -> payment status -> approved write-back -> independent read-back -> follow-up or exception.

1. `HubSpotDealSource.fetch` reads closed-won deals in a close-date window (stage by pipeline metadata, never by label), with contacts,
   companies and line items, then HubSpot invoices and their payments when that capability is opted in.
2. Billing evidence from Stripe, QuickBooks or Xero arrives as canonical `Invoice` / `Payment` objects through the existing normalizers.
3. `reconcile_deals` is deterministic. Categories: won-not-billed, within grace, billed-not-due, overdue, partial, amount mismatch,
   payment-record mismatch, paid-deal-not-updated, paid-reconciled, link-unconfirmed. A deal links to an invoice only by an explicit reference
   (`hubspot:deal:<id>`, `HS-DEAL-<id>`, metadata, or a CRM association). A look-alike (same customer) is shown as a candidate, never linked.
   Ordering is outstanding x days overdue. No learned ranking.
4. `propose_writebacks` produces proposals bound to their exact content (digest). Editing a proposal invalidates its approval.
5. `DealToCashExecutor.execute` refuses without an approval naming a person, checks the capability's `permitted(opted_in)` gate and the data-use
   gate, records its intent in the write journal, performs the write, then re-reads the object with a separate GET and compares. Provider "200" is
   not success: a mismatch or unreadable object is `REFUTED` and the receipt is `HELD`. See "Restart durability" below.
6. Overdue findings feed the existing receivables follow-up path (draft only; sending stays human).

Write-backs, in order of preference: (a) deal properties `redevops_payment_status`, `redevops_invoice_ref`, `redevops_exception` (never stage,
never amount); (b) a task on the deal (opt-in, unverified scope); (c) a **draft** invoice (opt-in, unverified; never opened or sent).

## 2. What HubSpot exposes (official docs read 2026-12-12; re-check before relying)

| Surface | API | Scope | Notes |
|---|---|---|---|
| Deals | `POST /crm/v3/objects/deals/search`, `GET /crm/v3/objects/deals/{id}` | `crm.objects.deals.read` | Search: 5 req/s per account, 10,000 results cap, only the daily rate-limit headers (observed). Reads are paged 100 at a time; the adapter flags `truncated` when the cap is reached or `total` exceeds what was returned (6.4) |
| Deal stage | pipelines API | `crm.objects.deals.read` | closed-won is pipeline metadata (`isClosed` plus probability), so it is read, not guessed |
| Contacts / companies | batch read | `crm.objects.contacts.read`, `crm.objects.companies.read` | |
| Line items | batch read | `crm.objects.line_items.read` | amount = sum of line items when the deal amount is unset |
| Associations | v4 `/crm/v4/objects/{from}/{id}/associations/{to}` | read scope of each object | HUBSPOT_DEFINED type ids in the adapter |
| Invoices | `/crm/v3/objects/invoices` | `crm.objects.invoices.read` | amount properties are not in the official guide; real names and real behaviour recorded in 6.3 (`hs_amount_billed`, `hs_balance_due`, `hs_amount_paid`, `hs_invoice_status_details`). Not usable: `hs_payment_status` (always empty) and `hs_days_overdue` (a date, not a count) |
| Commerce payments | `/crm/v3/objects/commerce_payments`, v4 associations | `crm.objects.commercepayments.read` (optional) | 403 is reported as `payments_unavailable`, not a failure |
| Quotes | documented, not built | `crm.objects.quotes.read` | named as `documented_not_built` in the registry |
| Deal property update | `PATCH /crm/v3/objects/deals/{id}` | `crm.objects.deals.write` | documented; naturally idempotent |
| Tasks | `POST /crm/v3/objects/tasks` | no task-specific scope exists on the token (6.2); creation worked (6.7); which held scope it needs is **UNCONFIRMED** | opt-in |
| Invoice create | `POST /crm/v3/objects/invoices` | `crm.objects.invoices.write` exists on the test token (6.2), absent from the official scopes page | draft only; a draft created from the adapter's request has zero amounts (6.8) |
| Record a payment on an invoice | `POST /crm/v3/objects/commerce_payments` + association to the invoice | `crm.objects.commercepayments.write` | the invoices guide says a payment cannot be recorded via the API, but on the test account an external-revenue record (processor `none`, needs `hs_initial_amount` and `hs_initiated_date`) associated to an open invoice updates paid, balance and status (6.1). Used only to seed the test account; the Mission never writes payments |

Tiers: the docs read do not name a subscription tier for invoices or quotes (quotes: "payable quotes require HubSpot payments or Stripe
processing"). Do not assume a tier; confirm in the test account (6.1). Granular scopes for line items, invoices, quotes, orders, carts and
subscriptions are available to all accounts; sensitive-property scopes are Enterprise only. Rate limits by tier for private apps: Free and
Starter 100 per 10 s and 250,000 per day; Professional 190 and 625,000; Enterprise 190 and 1,000,000; 250 per 10 s with the API Limit Increase.
OAuth apps: 110 per 10 s per installing account. The daily cap is shared by all private apps in the account. A 429 carries `policyName`:
`TEN_SECONDLY_ROLLING` is retried with capped exponential backoff, `DAILY` is not retried.

Search responses carry `x-hubspot-ratelimit-daily` and `-daily-remaining` only (observed 2026-12-12), not the ten-second headers a GET carries.

HubSpot has no `Idempotency-Key` header. A task or note carries `[rdo:<key>]` in its body and the adapter walks the deal's associations for the
marker before creating; if the walk cannot be completed it fails closed (no create).

## 3. Authentication and minimum scopes

Two paths, same bearer token on every call:

- **Hosted Connect (OAuth), read only.** `KNOWN_OAUTH["hubspot"]` requests exactly `SCOPES_READ`: `crm.objects.deals.read`,
  `crm.objects.contacts.read`, `crm.objects.companies.read`, `crm.objects.line_items.read`, `crm.objects.invoices.read`. Optional (granted if
  the account allows): `crm.objects.commercepayments.read`, `crm.schemas.deals.read`. Token endpoint: `https://api.hubspot.com/oauth/v3/token`;
  access tokens last 30 minutes; refresh with the refresh token. Env: `HUBSPOT_CLIENT_ID`, `HUBSPOT_CLIENT_SECRET`.
- **Write-back goes through a customer-created private app**, not the hosted consent, so that a read-only connection can never be silently
  upgraded. Minimum write scope: `crm.objects.deals.write`. Add the task and invoice scopes only after 6.2 shows they exist.
- Loopback OAuth for local runs: register `http://localhost:<port>/api/apps/connect/callback` as a redirect URL on the app.

Never paste a token into a prompt, log or ticket. Tokens are resolved by reference (`SecretResolver`) at the moment of use; errors are
credential-free and a 403 names the missing scope. `test_no_credential_reaches_a_report_a_receipt_or_a_gate_receipt` guards this.

### 3a. Authorization modes and workloads

The connection declares how it is authorized; `agentic_os/integrations/business/hubspot_authz.py` checks it before any request, and
`DataUseContext.authorization` (a `HubSpotAccess`) is what attests the data-use condition `customer_authorised_connection`: a bare flag no longer does
when an authorization is supplied.

| Mode | Token | Interactive AI Mission | Unattended non-AI | Technical testing |
|---|---|---|---|---|
| `USER_LEVEL_OAUTH` (default) | acts as the person; HubSpot computes their permissions | allowed | refused (a person's token is not a service identity; HubSpot question 4 is open) | allowed |
| `ACCOUNT_OAUTH` | app scopes; sees every record the app is scoped to | refused: "does not carry the person's permissions" | allowed | allowed |
| `SERVICE_KEY` | static, account-wide, no person | refused: "not enabled for AI-driven interactive workflows until HubSpot's requirements are clarified" | allowed | allowed on an attested test account only |

**Scope of the check.** It applies to a source or executor built with `DataUseContext.authorization` (a `HubSpotAccess`). A `HubSpotAdapter` built the older way (a bearer
resolved from a credential reference, no declared mode: `integrations/live.py`, the cross-provider experiment slots) is not mode-checked, and the bare
`customer_authorised` flag still attests the data-use condition for it; that path is for technical testing and fixtures, and must not be used for an
interactive AI Mission. A person-bound connection with no recorded owner, or a caller whose tenant differs from the connection's (including one that
states none), is refused.

A workload that does not say what it is counts as `INTERACTIVE_AI`. A person-bound mode also needs an **authenticated** principal (a verified
`AuthenticatedPrincipal`, or a `GatewayPrincipal` whose person is one; the gateway's `client_id` is recorded as the agent), and the principal and tenant
must be the connection's owner's. Refusals carry a code (`SERVICE_KEY_NOT_FOR_AI`, `ACCOUNT_OAUTH_NOT_FOR_AI`, `PRINCIPAL_MISMATCH`, ...), a reason and the
clause; the executor returns `REFUSED_AUTHORIZATION` and sends nothing.

**Connecting a person** (connectors `HubSpotOAuthClient`): `begin(principal, tenant)` returns the consent URL (PKCE S256, state bound to the person and
single use); `complete(code, state, principal=)` (the callback must be authenticated as the person who began the connect: `principal` is required, and an optional `tenant` must match) exchanges the code, introspects the token (mode, portal and scopes must be what was asked, otherwise the
refresh token is revoked again and the connection is refused) and stores the refresh token under a per-person reference. Access tokens are refreshed on
their 30-minute TTL, never on a 401; a rotated refresh token is stored before the new access token is used.

**No fallback.** One adapter holds one credential. A 401, 403, `MISSING_SCOPES` or not-visible answer comes back as `authorization_denied` with the
code `unauthorized`, `insufficient_scope` or `forbidden`; it is not retried with an account-level token, a service key or another person's token. A
missing contact or company read degrades with a note instead of borrowing a token.

**Principal-scoped data.** `hubspot_principal_store.py`: every cached record, retrieved context, derived artifact and receipt is tagged with the person
and the access basis; the fetch cache (`HubSpotDealSource(cache=True)`) uses it. A reader is served only their own entries, or those of a person they
provably cover (same portal, same tenant, both user-level, record scope `all`, a superset of the scopes); a connection whose record visibility is
unknown (`record_scope="unknown"`, the default) covers nobody. Entries live for one hour at most (session retention). The policy leaves
`derived_aggregated_data` UNKNOWN, so the gated store refuses to hold a derived artifact at all. Receipts kept for a person hold ids and digests only.

**Disconnect.** `DisconnectLifecycle.request(target, requested_by)`: record the request (the connection is blocked from this moment, across restarts),
then in order revoke the refresh token at HubSpot (`DELETE /oauth/v1/refresh-tokens/{token}`) and drop the access token locally, delete the stored
credential, purge cached and derived data for the person and connection, and seal a deletion receipt. Each step is journaled before and after (kernel
`EventStore`, hash-chained); `resume()` after a restart finishes whatever the journal shows open; a repeated request returns the same receipt; HubSpot
being unreachable leaves it `PENDING` with the credential kept for the retry. `verify(receipt)` re-checks the digest, the journal, the order of steps and
the live state. **Residual window:** HubSpot deletes the refresh token only; an access token issued before the revoke can still be accepted for up to 30
minutes, and the receipt records that time. This platform no longer sends it. **Retained** (ids, digests, states and verdicts; listed in every receipt):
the write journal, data-use receipts, authorization decisions, approval records and the deletion receipt, kept so that "did this happen" and "who may
have seen it" stay answerable. Whether an id or a digest is "Customer Data" under Developer Terms E is an open legal-review question. A `SERVICE_KEY`
connection has no refresh token: the receipt says the key is not revoked by this platform and must be deleted in HubSpot.

**MCP.** `GovernedMcpBridge(principal_bound=[server], principal_transport=fn)`: for such a server the shared transport is used for discovery and pin
checks only; a call, a read-back and a recovery read use `fn(server, tenant, subject)`, and if that returns nothing the call is refused
(`mcp_principal_credential_unavailable`). `CallContext.agent` and `McpReceipt.agent` record the agent. The shipped registry still keeps the hubspot
`mcp` channel UNKNOWN (denied); the tests use a permissive test registry to prove the propagation only.

**Learning stays off.** The policy denies adaptive learning, training and pooling for every HubSpot capability and for anything derived; there is no
learning path in the source or the executor (`test_nothing_derived_from_hubspot_data_can_enter_a_learning_corpus`).

## 4. Data-use policy (provider_data_use.yaml, `hubspot`)

Declared from HubSpot Developer Terms ("Last Modified: May 4, 2026"). `legal_review: UNREVIEWED`: counsel has not seen this.

- Runtime adaptive learning, model training/fine-tuning, cross-customer learning: **PROHIBITED** (B.8, B.8(b)). The single-customer carve-out
  is not exercised. Ranking and learning from HubSpot data stay OFF; the Mission's ordering is arithmetic.
- External model egress and third-party sharing: **UNKNOWN, therefore denied** (C.1 express permission).
- Persistent copies: session retention only (B.6, A.6). The approval queue is in-process; receipts hold ids, digests and verdicts.
- Agent registration: `rest` channel declared `NO` with confidence UNCONFIRMED; `mcp` channel UNKNOWN (denied). HubSpot's MCP server acts as
  the signed-in user and is not used. Metering: `NONE`, UNCONFIRMED.

## 5. Developer test account (the live path)

1. Create a free developer account, then a developer test account (Test Accounts page or API; test accounts expire after inactivity and can be
   renewed with an OAuth token from an app in the same developer account). Whether Commerce Hub invoices and payments exist in a test account is
   not stated in the docs read: check in the UI first.
2. Create a private app with the scopes in section 3.
3. Create the three deal properties (text, group `dealinformation`): `redevops_payment_status`, `redevops_invoice_ref`, `redevops_exception`.
   The Mission checks them with `crm.property.read` and suppresses deal updates, with a note, if any is missing.
4. Seed: two pipelines is not needed; seed three closed-won deals matching the fixtures (paid, unbilled, overdue) with a contact, company and
   line items each, and an invoice and payment where the account supports them.
5. Keep the token in your secret store; reference it by name only.

State of the test account after the 2026-12-12 second pass: the three properties exist; three synthetic closed-won deals are kept for demonstration
(`RDO-DEMO Deal A/B/C (synthetic)`, 4,200.00 / 3,550.00 / 2,250.00 USD, each with a synthetic company, contact and line item). Each now also has one
synthetic invoice with a line item, opened (never sent): A paid in full, B partially paid (1,000.00 of 3,550.00, not yet due), C open and overdue (due
2026-11-01, unpaid). A and B carry one external-revenue commerce payment each. The Mission therefore reports C `OVERDUE`, B `BILLED_NOT_DUE`
(desired state `partially_paid`) and A `PAID_DEAL_NOT_UPDATED`, from HubSpot evidence alone. Everything created is listed in a local manifest outside
the repositories and is removable. Reproducibility limits: section 6.1.

## 6. Live verification checklist (each item flips a `live:` flag only when it passes and is recorded)

Run 2026-12-12 against the developer test account (DEVELOPER_TEST, checked by `GET /account-info/v3/details` before every write; scripts aborted
on any other portal). Details and status codes: `hubspot-live-evidence-2026-12-12.md`. PASS / PARTIAL / NOT RUN / UNKNOWN below are the whole claim.

1. **PASS (states reproduced), with limits.** Invoices, commerce payments and quotes exist in a developer test account (schemas readable: 147 / 136 / 209
   properties). Reproduced through supported operations on synthetic data: an invoice with line items and associations (deal, contact, company), opened
   by `PATCH hs_invoice_status=open` (needs one contact and one line item); unpaid-not-due, open-overdue, partially paid and paid invoices (the last two by
   associating a `commerce_payments` record: `hs_initial_amount`, `hs_initiated_date`, processor `none`, method `other`, status `succeeded`). **Not
   reproducible** here: a payment made by a customer through HubSpot payments or Stripe processing, refunds, failed or disputed payments, and a sent
   invoice (never attempted). The `paid` and `partially_paid` states are HubSpot's roll-up of a manually recorded external payment, not a customer
   payment event. Opening an invoice on synthetic contacts set none of the send indicators; HubSpot's own notification rule on open was not found in
   the documents read, so that is an observation. Subscription tier of the account was not determined.
2. **PASS for the question asked, with a caveat.** `POST /oauth/v2/private-apps/get/access-token-info` (documented for legacy private apps)
   answered 200 for this service key and returns the scope list. The token holds `crm.objects.deals.read/write`, `contacts.read/write`,
   `companies.read/write`, `line_items.read/write`, `invoices.read/write`, `commercepayments.read/write`, `quotes.read/write`,
   `crm.schemas.deals.read/write` and `crm.schemas.invoices.read/write`. It holds **no** task, note or engagement scope: HubSpot does not list
   one. Task creation worked (6.7), so tasks do not need an engagement scope of their own; which of the held scopes they need is **not**
   shown by this token (it holds all of them). A reduced-scope key would show it; none was tried. `SCOPES_WRITEBACK_OPTIONAL` already names
   `contacts.write` and `invoices.write`; no change.
3. **PASS.** Names and values. `GET /crm/v3/properties/invoices` (200) lists the amount-like properties; the connector path then read three real
   invoices (billed, partially paid, paid) and a raw `GET` per invoice plus raw v4 associations agreed on amount, balance, paid, status, due date,
   currency, number and linked deal and payments. Traps found: `hs_payment_status` is always empty; `hs_days_overdue` holds the due date, not a count
   (the Mission derives days overdue from `hs_due_date`); a freshly created draft has no `hs_amount_billed` for several seconds (a null amount stays
   unknown, not zero); partial payment shows as `hs_invoice_status` `open` with `hs_invoice_status_details` `partially_paid`. The adapter now also
   requests `hs_amount_billed`, `hs_balance_due`, `hs_amount_paid` and `hs_invoice_status_details`, and the paid amount falls back from
   `total - balance` to `hs_amount_paid` to the total only for `paid`. `commerce.invoice.read` is `live_verification: VERIFIED` (a billed and a paid
   invoice were genuinely read). The `AMOUNT_MISMATCH` and `PAYMENT_RECORD_MISMATCH` logic is covered by unit tests on the real shapes; no live deal had a
   mismatch and none was manufactured.
4. **PASS (to 105 results); the 10,000 cap is unit-tested only.** 105 synthetic bulk deals (batch create, then batch archive, cleanup verified): the
   adapter's search returned all 105 with `limit` 100 (2 pages) and `limit` 50 (3 pages), unique ids, `total` 105, not truncated; with a page budget
   of 2 x 50 it returned 100 and reported `truncated` with `total` 105. The 10,000-result cap needs 10,000 objects and was not created: unit tests cover
   a walk that reaches the cap (reports `truncated` with the count) and `total` greater than the records returned. Search returns only the daily
   rate-limit headers.
5. **PARTIAL.** One 429 was provoked with a raw burst (190 requests in 3.9 s, the documented ten-second limit): body `policyName`
   `TEN_SECONDLY_ROLLING`, headers max 190 and remaining 0, no `Retry-After`. The adapter's read straight afterwards succeeded without needing a sleep,
   so **the adapter's backoff against a real 429 was not exercised live**; it is unit-tested with the recorded shapes (ten-second 429 retried with capped
   backoff, daily 429 not retried, exhausted 429 on a write is a definite failure, 5xx on a write is uncertain). GET headers on this account show daily
   1,000,000 and ten-second max 190 (the published Enterprise figures; the tier itself was not read).
6. **PASS.** Deal-property update through `DealToCashExecutor` with an approval, on a scratch deal: status `EXECUTED_VERIFIED`, one PATCH
   (200), then an independent raw GET matched. Same executor again: `DUPLICATE_SUPPRESSED`, no extra PATCH. A fresh executor with the same
   proposal: refused by the adapter's precondition (`expected` value changed), no PATCH, deal `hs_lastmodifieddate` unchanged. Re-running the
   whole investigation proposed no further update. A proposal edited after approval was refused (`REFUSED_NO_APPROVAL`).
7. **PASS.** Task create twice with one idempotency key (second from a fresh executor, so only the provider-side marker walk could dedupe):
   same task id both times, one task associated to the deal (raw v4 GET). With the association walk forced to fail (injected 500 on the
   walk's GET, retried 3 times): outcome `FAILED`, zero `POST /objects/tasks` sent, still one task.
8. **PASS (draft stays draft).** Draft invoice via the executor: `EXECUTED_VERIFIED`, `hs_invoice_status` = `draft`, `hs_number` `INV-DRAFT`,
   associated to the deal and one contact. Repeat from a fresh executor returned the same invoice (one invoice on the deal). Never opened or
   sent. The draft has no amounts (`hs_subtotal` 0.00): the adapter creates no line items (the seeded invoices of 6.1 were built with line items by a
   test script, not by the adapter).
9. **NOT RUN.** Dated API versions (not in the scope of this pass).
10. **NOT RUN** (excluded from this pass).
11. **PASS.** Restart durability across separate OS processes on the test portal (details in the evidence file): a verified write replayed after a restart
   is `DUPLICATE_SUPPRESSED` with no second write; a write applied but never acknowledged (process killed) is `RECOVERED_VERIFIED` by an independent
   lookup with no second write (task by marker walk, deal property by comparing the deal); a process killed before the request was sent is not
   repeated inside the 30 s quiet period (`REFUSED_UNRESOLVED`) and is executed once after it; an edited proposal is still refused after a restart
   (`REFUSED_NO_APPROVAL`). The journal is `agentic_os/integrations/business/deal_to_cash_journal.py` (kernel `EventStore`, hash-chained, fsync, no
   record content). Without a journal path the executor keeps the in-memory behaviour, which still never repeats an uncertain write.

Scratch objects of 6.6 to 6.8 (one deal, one contact, one task, one draft invoice) were deleted afterwards (`DELETE` 204, then 404 on GET).

## 7. Open items

- Confirm the `rest` channel needs no agent registration, and that HubSpot API use is not metered (both UNCONFIRMED). Set `rest.required: UNKNOWN`
  to block all REST calls until confirmed.
- The data-use mapping of the HubSpot Developer Terms is `UNREVIEWED` by counsel: every capability stays opt-in or denied until it is reviewed, and the
  HubSpot Usage Guidelines page has not been read.
- Open design choice: whether write-back via a customer-created private app is the supported consent model, or a separate OAuth write app is wanted.
- Live scripts against a HubSpot developer test account need two environment variables, with no default: `REDEVOPS_HUBSPOT_ALLOWED_PORTAL` (the
  configured developer test portal id; unset means the live slot refuses to run) and `REDEVOPS_HUBSPOT_FORBIDDEN_PORTALS` (comma-separated portal ids
  that are refused outright). The portal must also report account type `DEVELOPER_TEST`.

## 8. Honest status

The registry no longer has one `live` flag. Each HubSpot row has five independent fields (`live_verification`, `minimum_scope_qualification`,
`oauth_qualification`, `commercial_eligibility`, `availability`); `status` stays the contract tier. A capability is usable only when it is
`VERIFIED`, `DEFAULT` and not `BLOCKED`; `permitted(opted_in)` is the gate the executor uses.

- **live_verification VERIFIED (one developer test account, 2026-12-12; evidence file named in each row):** `crm.deal.search`, `crm.deal.read`,
  `crm.contact.read`, `crm.company.read`, `crm.pipeline.read`, `crm.property.read`, `commerce.invoice.read` (a billed, a partially paid and a paid
  invoice read and cross-checked), `crm.deal.update` (approved write plus independent read-back; repeat and restart are no-ops), `crm.task.create`
  (one task per key; fails closed on a failed walk; recovered after a restart) and `commerce.invoice.draft.create` (stays draft). The last three are
  `availability: OPT_IN`.
- **live_verification NOT_VERIFIED:** `crm.contact.upsert`, `crm.note.create`.
- **minimum_scope_qualification NOT_QUALIFIED (all rows):** the one token held every relevant scope, so no capability's minimum scope was shown. The
  scope list in 6.2 is what the token held, not what each call needs.
- **oauth_qualification NOT_QUALIFIED (all rows):** the evidence used a service key as a bearer token. The OAuth path was not run.
- **commercial_eligibility UNKNOWN (all rows):** a service key that holds every scope working on a test account is **not** evidence of commercial
  compliance. `hubspot-authorization-terms.md` concludes a broad service key cannot meet HubSpot's AI-connector rule and leaves the question
  unresolved; counsel has not reviewed it. Nothing here changes the Developer Terms gating (section 4).

- **User-level authorization (2026-12-12 work): implemented and tested OFFLINE, not live-qualified.** Two users with different record access, token
  expiry, refresh, rotation, revocation and 401/403 answers were exercised against a stateful fake HubSpot (`redevops_connectors.providers.hubspot_fake`).
  That the real service behaves like the fake (the exact not-visible status, `isUserLevel` introspection, the v1 refresh-token DELETE, rotation, user-level
  coverage of the properties API and bulk associations) is exactly what the live qualification must show. See "NOT live-qualified" in
  `hubspot-live-evidence-2026-12-12.md`. No registry field changed: `oauth_qualification` and `minimum_scope_qualification` NOT_QUALIFIED,
  `commercial_eligibility` UNKNOWN.

"Live" means one account, one token that holds every relevant scope, synthetic data; it says nothing about a customer tenant, other tiers, volume or a
reduced-scope key. Everything about Stripe, QuickBooks and Xero is unchanged by these passes.

What the live passes found that fixtures could not:

- (first pass) The association block of a deal read names line items `"line items"` (with a space) and lists a company once per association type. The
  adapter looked for `line_items`, so it never read a deal's line items; companies appeared twice. Fixed (`_association_ids`) with a regression test.
- (second pass) `hs_payment_status` is empty in every state and `hs_days_overdue` is a date; a fresh draft invoice has no amounts for several seconds; a
  partly paid invoice stays `open` and says `partially_paid` only in `hs_invoice_status_details`; a payment's `hs_has_associated_invoice` lags. None
  produced a wrong amount, but the adapter now requests `hs_amount_billed`, `hs_balance_due`, `hs_amount_paid` and `hs_invoice_status_details`, derives
  the paid amount with a fallback chain, and flags `outcome_unknown` on a write that may have been applied (5xx or transport error) so the executor
  never repeats it blindly. A `locate` method gives the executor a read-only recovery lookup.

Open: the 10,000 cap against the live service, the adapter's backoff against a live 429, a customer-originated payment, refunds and failures (not
reproducible in the sandbox), a reduced-scope key (needed for `minimum_scope_qualification`), the OAuth path (for `oauth_qualification`), dated API
versions, and the cross-provider run. Next steps: a second service key holding only the read scopes (`crm.objects.deals.read`,
`contacts.read`, `companies.read`, `line_items.read`, `invoices.read`, optionally `commercepayments.read` and `crm.schemas.deals.read`), then keys that add
one write scope at a time (`deals.write` alone for `crm.deal.update`; `deals.write` versus `contacts.write` for `crm.task.create`; `invoices.write` plus the
read scopes for `commerce.invoice.draft.create`), each with a one-scope-short check that a 403 names the missing scope.
