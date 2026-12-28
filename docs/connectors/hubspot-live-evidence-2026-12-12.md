# HubSpot deal-to-cash: live evidence, 2026-12-12

First live pass of the connector against **one HubSpot developer test account** (account type `DEVELOPER_TEST`).
The production portal was not touched. Every script called `GET /account-info/v3/details` first and aborted without writing unless the portal
was the test account. The token was injected from a secret store for the run only and is not recorded anywhere. Only synthetic data was written
(names `RDO-DEMO ...` / `RDO-SCRATCH ...`, `example.com` e-mail addresses). No HubSpot record content appears here: counts, statuses, property
names and verdicts only. HubSpot data was not sent to any model, log sink or training set.

Credential type: a HubSpot **service key** used as a bearer token (not OAuth). The connector's real path was used: `default_adapter_factory`
(`HubSpotAdapter` + `UrllibTransport`) with `EnvSecretResolver` reading the token from an environment mapping, `HubSpotDealSource`,
`investigate`, and `DealToCashExecutor`. Nothing was reimplemented; the only wrapper was a transport that counts calls and, for 6.7, injects a 500.

| Runbook | Call (endpoint) | Result |
|---|---|---|
| 5.3 | `GET /crm/v3/properties/deals/{redevops_payment_status,redevops_invoice_ref,redevops_exception}` then `POST /crm/v3/properties/deals` | 404 each, then 201 each (text, group `dealinformation`); later reads 200 |
| 5.4 | `POST /crm/v3/objects/{companies,contacts,deals,line_items}`, `PUT /crm/v4/objects/deals/{id}/associations/default/{companies,contacts,line_items}/{id}` | 201 / 200; 3 deals (4,200.00 / 3,550.00 / 2,250.00 USD, closedwon), each with 1 company, 1 contact, 1 line item; no duplicates (counts checked) |
| 6.1 | `GET /crm/v3/objects/{invoices,commerce_payments,quotes}` | 200, 0 records each |
| 6.1 | `GET /crm/v3/properties/{invoices,commerce_payments,quotes}` | 200; 147 / 136 / 209 properties |
| 6.2 | `POST /oauth/v2/private-apps/get/access-token-info` | 200 for a service key (documented for legacy private apps only); returns the scopes. Holds deals, contacts, companies, line_items, invoices, commercepayments and quotes read+write and the deals/invoices schema scopes. No task, note or engagement scope listed |
| 6.3 | `GET /crm/v3/properties/invoices` | 200. Amount-like: `hs_amount_billed` (number), `hs_balance_due` (number), `hs_amount_paid` (calculated), `hs_subtotal`, `hs_discounts_total`, `hs_taxes_total`; status: `hs_invoice_status`, `hs_payment_status`; also `hs_due_date`, `hs_days_overdue` (calculated), `hs_currency`, `hs_number` |
| read path | `GET /crm/v3/pipelines/deals`, `POST /crm/v3/objects/deals/search`, `GET .../deals/{id}`, `POST .../{contacts,companies}/batch/read` | all 200; 3 deals, 3 contacts, 1 pipeline with `closedwon` as closed and probability 1.0; deals normalise to the seeded amounts, USD, `closedwon`; findings: 3 x WON_NOT_BILLED (no billing evidence exists); proposals: a deal update and a task per deal |
| read path defect | association block of `GET .../deals/{id}?associations=...` | line items arrive under `"line items"` (space) and a company is listed once per association type. Adapter read zero line items; fixed (`_association_ids`), regression test added; after the fix 1 line item per deal, totals equal the deal amounts |
| 6.4 | `POST .../deals/search` with `limit=1` | 200 x3 pages, `total` 3, cursor followed. Not tested: more than 100 results, the 10,000 cap. Search responses carry `x-hubspot-ratelimit-daily` and `-daily-remaining` only; GET responses also carry max, remaining, interval 10000 ms, secondly |
| 6.6 | `PATCH /crm/v3/objects/deals/{scratch}` via the executor, `GET` read-back | PATCH 200, `EXECUTED_VERIFIED`; independent GET matched; repeat on the same executor `DUPLICATE_SUPPRESSED` (0 extra PATCH); repeat on a fresh executor refused by the precondition (0 PATCH, last-modified unchanged); re-investigation proposes no update; edited proposal refused |
| 6.7 | `POST /crm/v3/objects/tasks` via the executor; `GET /crm/v4/objects/deals/{id}/associations/tasks` | task created once (201), second run from a fresh executor returns the same task, exactly 1 task on the deal. Walk forced to fail (injected 500, 4 GETs): `FAILED`, 0 task POSTs |
| 6.8 | `POST /crm/v3/objects/invoices` via the executor; `GET /crm/v3/objects/invoices/{id}` | created, `hs_invoice_status` `draft`, `hs_number` `INV-DRAFT`, `hs_subtotal` 0.00; associated to deal and contact; repeat returns the same invoice. Never opened or sent |
| cleanup | `DELETE` on the scratch invoice, task, deal, contact | 204 each; `GET` afterwards 404; task search for the scratch subject: 0; invoices in the account: 0 |

First-pass items not run at that time (6.5 429, paging beyond 100, any non-draft invoice, any commerce payment) are covered by the second pass below.
Not run in either pass: 6.9 (dated versions), 6.10 (cross-provider), contact upsert and note create through the adapter. The account's two other
tasks and two other contacts are HubSpot's own sample records (source `INTERNAL_PROCESSING`), not created by this pass.

## Second pass, 2026-12-12: invoice states, independent reads, paging, 429, restart

Same account, same guards (portal identity and `DEVELOPER_TEST` re-checked before every write; token injected for the run only). Synthetic data
only. Nothing was sent: see "No external communication" below. Scripts were kept outside the repositories; the ids of everything created were kept in a
scratch manifest used for cleanup and are not reproduced here.

### Invoice scenarios (the three synthetic deals)

| Deal (amount) | State seeded | How |
|---|---|---|
| A (4,200.00) | paid in full, due in the future | invoice with one line item, associated to the deal, the contact and the company; opened; one `commerce_payments` record of 4,200.00 associated to the invoice |
| B (3,550.00) | partially paid (1,000.00), due in the future | same, with a payment of 1,000.00 |
| C (2,250.00) | open and overdue (due date in the past), unpaid | same, no payment |

An unpaid, not-yet-due state exists transiently: A and B were open and unpaid with nothing paid before their payments were recorded (read and
recorded before the payment step); no fourth invoice was kept. Calls: `POST /crm/v3/objects/{invoices,line_items,commerce_payments}`,
`PUT /crm/v4/objects/invoices/{id}/associations/default/{deals,contacts,companies,line_items}/{id}` and, for payments, the invoice to
`commerce_payments` association, `PATCH /crm/v3/objects/invoices/{id}` with `hs_invoice_status` `open`. Seeding is idempotent (a local manifest plus a search by a synthetic purchase-order tag for invoices and by
`hs_external_reference_id` for payments before each create); the manifest lists every created object so cleanup is complete.

What the real shapes showed (all of it is encoded in adapter and normalizer tests):

- An invoice opens only with at least one contact and at least one line item. A fresh draft has no `hs_amount_billed` for several seconds; reading
  it too early returns a null amount, which the adapter must not treat as zero (amount stays unknown).
- A `commerce_payments` record needs `hs_initial_amount` and `hs_initiated_date` (creating without the date returns 400). With
  `hs_processor_type` `none`, `hs_payment_method_type` `other` and status `succeeded`, associating it to an open invoice moves the invoice: partial
  payment gives `hs_amount_paid` > 0, `hs_balance_due` reduced and `hs_invoice_status_details` `partially_paid` (`hs_invoice_status` stays `open`);
  full payment gives `hs_balance_due` 0, `hs_invoice_status` `paid` and a `hs_payment_date`. The roll-up takes a few seconds.
- `hs_payment_status` stayed empty in every state. It cannot be used. The status detail property is `hs_invoice_status_details`.
- `hs_days_overdue` is a date (the due date), not a count of days. The Mission computes days overdue from `hs_due_date` and the report date.
- A payment's `hs_has_associated_invoice` reads `false` right after association while the invoice already reflects it; the v4 association from the
  invoice is the reliable link.

### Independent reads against the real connector path

| Check | Result |
|---|---|
| `commerce.invoice.read` through `HubSpotAdapter` + `UrllibTransport` | `ok`, three invoices, two payments, no `payments_unavailable` |
| Amounts, balances, status, due dates, deal association: connector path vs. separate raw `GET /crm/v3/objects/invoices/{id}` and raw v4 association reads | identical for all three invoices (billed, paid, balance, status, due date, currency, number, 1 deal each) |
| Payments linked to invoices (raw v4 reads) | A: 1, B: 1, C: 0; connector agrees |
| Normalised records | A: paid 4,200.00 of 4,200.00; B: paid 1,000.00 of 3,550.00, outstanding 2,550.00; C: paid 0 of 2,250.00, 41 days past due |
| Mission findings | C `OVERDUE` (41 days), B `BILLED_NOT_DUE` desired state `partially_paid`, A `PAID_DEAL_NOT_UPDATED` desired state `paid`; proposals: deal updates for C and A only |
| `AMOUNT_MISMATCH` / `PAYMENT_RECORD_MISMATCH` | exercised with the real shapes in unit tests (a billed total different from the deal amount; a paid invoice with no payment record); live deals have invoices equal to the deal amounts, so no live mismatch occurred and none was manufactured |

Adapter changes (regression tests in both repositories; the real shapes exposed no normalizer defect and no wrong amount): the paid amount for an invoice now falls back from `total - balance` to
`hs_amount_paid`, then to the total only when the status is `paid`; `hs_amount_billed`, `hs_balance_due`, `hs_amount_paid` and
`hs_invoice_status_details` are requested by default; a null billed amount stays unknown instead of reading as zero. No normalizer defect surfaced
with the real shapes.

### No external communication

Opening an invoice (`hs_invoice_status` `open`) was done on synthetic contacts (`example.com`). After each open, the invoice was read for every
send-related indicator the property schema offers (sent / delivered / email / payment-link / share fields): none was set, and no send was requested.
HubSpot's own statement about notification on open was not found in the documents read, so this is an observation, not a guarantee. No real payment
was collected: the commerce payments are external-revenue records with processor `none`.

### Pagination, rate limits and the 10,000 cap

| Check | Result |
|---|---|
| Synthetic bulk: 105 deals created by `POST /crm/v3/objects/deals/batch/create` (100 + 5), `RDO-SCRATCH` names, no associations | 201 x2 |
| Adapter search, `limit` 100 | 2 pages, 105 deals, `total` 105, `truncated` false; 105 unique ids; every bulk id found |
| Adapter search, `limit` 50 | 3 pages, 105 deals, not truncated |
| Adapter search with a page budget of 2 x 50 | 100 deals, 2 pages, `truncated` true, `total` 105 (the shortfall is reported, not hidden) |
| Cleanup | `POST /crm/v3/objects/deals/batch/archive` 204 x2; sampled bulk deals no longer readable; the three demo deals were untouched |
| 10,000-result cap | **not exercised live** (it would need 10,000 synthetic objects). Unit tests cover it: a page walk that reaches the cap reports `truncated` with the count, and `total` greater than the records returned reports `truncated` even without the cap |
| Search rate-limit headers | daily pair only (`x-hubspot-ratelimit-daily`, `-daily-remaining`) |

Rate limit: one 429 was provoked on purpose, with a raw GET burst on one cheap read endpoint (10 threads, stopping at the first 429). The 429 arrived at
the 190th request in 3.9 s, which equals the documented 190 per 10 s. Body: `policyName` `TEN_SECONDLY_ROLLING`, message "You have reached your
ten_secondly_rolling limit.", rate-limit headers show max 190 and remaining 0 (no `Retry-After` header was seen). The GET headers on this account
report a daily limit of 1,000,000 and ten-second max of 190, the published Enterprise-tier figures; the account details do not name the tier, so this
is a hint, not a finding. The burst stopped at the first 429 (nothing was retried against the limit). The adapter then read a contact through the connector path
immediately afterwards: 200, no sleep needed, because the rolling window had already moved. **The adapter's own backoff against a live 429 was therefore not
exercised**: the burst bypassed the adapter by design, so no adapter request received a 429. What is tested: unit tests with the recorded 429 shape
(a `TEN_SECONDLY_ROLLING` 429 is retried with capped exponential backoff, honouring a bounded `Retry-After`, and then succeeds; a `DAILY` 429 stops and is
reported, never retried; a write whose retries are exhausted by 429 is a definite failure, not an unknown outcome, because a 429 is rejected before the
write is applied; a 5xx on a write, by contrast, is an unknown outcome and is not replayed).

### Durable duplicate suppression across restarts

Design: the executor writes an event-sourced journal (`deal_to_cash_journal.py`, on the kernel `EventStore`: hash-chained JSONL, fsync, file lock;
the same pattern as `governed_mcp/journal.py`). Order: planned, sent (flushed before the request), outcome, read-back, resolved. A restart replays the
file, so no state lives in memory. Cases kept apart: (a) a recorded verified outcome is returned and nothing is sent again; (b) an uncertain prior
outcome (request sent, no recorded answer, or a failed answer that may have been applied) is resolved by an independent lookup (tasks: the marker walk;
property updates: compare the deal with the intended and expected values; invoices: the deal association walk) and otherwise refused, never blindly
repeated; a lookup that finds nothing only counts as proof of absence after a quiet period (30 s here) because a timed-out request may still be applied;
(c) approval binding, independent read-back and receipts are unchanged. Every scenario ran as separate OS processes (`subprocess`, fresh interpreter each
time) on the real portal, with a fault-injecting transport (`os._exit(137)` before or after the request):

| Scenario | Result |
|---|---|
| S1 write, process exits, new process with the same approved proposal | first: `EXECUTED_VERIFIED`, 1 write; restart: `DUPLICATE_SUPPRESSED`, 0 writes, same task reference; 1 task carries the key (raw read) |
| S2 task written, process killed before the answer was read | raw read: 1 task; restart: `RECOVERED_VERIFIED` through the marker walk, 0 writes, receipt `SUCCEEDED`; still 1 task |
| S3 process killed before the request was sent; restart inside the quiet period, then after it | inside: `REFUSED_UNRESOLVED` (0 writes, message names the quiet period); after: `EXECUTED_VERIFIED`, 1 write, 1 task; journal shows 2 attempts |
| S4 property update applied, process killed, restart | raw read shows the value; restart: `RECOVERED_VERIFIED`, 0 writes, last-modified unchanged; a second restart `DUPLICATE_SUPPRESSED` |
| S5 approval binding after a restart: edited proposal with the original approval | `REFUSED_NO_APPROVAL`, 0 writes |
| Journal | chain verifies; no open writes remain; the file holds ids, digests, states and attempt counts only (no record content, a check confirmed it holds no subject text) |

Scratch objects (one contact, one deal, three tasks) were deleted afterwards (204, then 404). Unit tests (`tests/test_hubspot_restart_durability.py`,
16 tests) cover the same cases plus a replay whose read-back no longer matches, a lookup that cannot complete, a property changed by someone else
(ambiguous, refused), 5xx versus 4xx on a write, approval checked before the journal on every path, hash-chain integrity and exactly one winner in a
claim race, and a journal that cannot be written (the write is not sent).

### Limitations, stated plainly

- Not reproducible through supported operations on this account: a customer-originated payment through HubSpot payments or Stripe processing
  (payments here are manually created external records, processor `none`); an invoice sent to a customer; refunds, failed or disputed payments; payment
  failure states. The `paid` state reached here is HubSpot's own roll-up of a recorded payment, which is the same property set the connector reads, but it
  is not the same event as a customer paying.
- `hs_days_overdue` and `hs_payment_status` are not usable (above); the overdue state comes from the due date.
- Tier of the account, billed volume and a reduced-scope key remain unverified. One service key holding every relevant scope was used.

### Registry (taxonomy fields, not the old `live` flag)

`live: true` was replaced by five independent fields: `live_verification`, `minimum_scope_qualification`, `oauth_qualification`,
`commercial_eligibility`, `availability` (see `INTEGRATION_NOTES.md`). On this evidence:

- `live_verification: VERIFIED` (this file, 2026-12-12): `crm.deal.search`, `crm.deal.read`, `crm.contact.read`, `crm.company.read`, `crm.pipeline.read`,
  `crm.property.read`, `crm.deal.update`, `crm.task.create`, `commerce.invoice.draft.create`, and now `commerce.invoice.read` (a billed, a partially paid
  and a paid invoice, plus payments, were genuinely read and cross-checked).
- `crm.contact.upsert`, `crm.note.create`: `NOT_VERIFIED`.
- `minimum_scope_qualification`: `NOT_QUALIFIED` for every HubSpot row: the one token held every scope, so no scope was shown to be necessary or sufficient.
- `oauth_qualification`: `NOT_QUALIFIED`: this evidence used a service key, not the OAuth flow.
- `commercial_eligibility: UNKNOWN` for every HubSpot row. A broad service key working against a test account is **not** evidence of commercial
  compliance; `hubspot-authorization-terms.md` says a service key does not meet HubSpot's AI-connector rule and does not change the value.
- `availability`: `commerce.invoice.read` and the read capabilities `DEFAULT`; `crm.deal.update`, `crm.task.create`, `commerce.invoice.draft.create` `OPT_IN`.

Scope: one account, one token holding every relevant scope. Not evidence about customer tenants, tiers, volume or reduced scopes.

## NOT live-qualified: needs OAuth apps and two test users

Nothing in this file shows that HubSpot OAuth, user-level access, per-user record visibility, refresh-token revocation or any reduced scope works.
Everything above used one service key. The user-level authorization work (`hubspot_authz.py`, `hubspot_principal_store.py`, `hubspot_lifecycle.py`) was
tested **offline** against a stateful fake HubSpot (two users, one seeing all deals and one only deals they own; token expiry, refresh, rotation,
revocation; 401 and 403 answers). No HubSpot call was made, and no registry field changed:
`oauth_qualification` and `minimum_scope_qualification` stay `NOT_QUALIFIED`, `commercial_eligibility` stays `UNKNOWN` on every HubSpot row.
A technical live verification (service key, developer test account) is not commercial authorization and is not read as one.

What the fake assumes, each of which the live run must confirm or correct:

- a deal the user may not see answers **403** (the fake's `not_visible_status`; HubSpot might answer 404, which the adapter reports as an ordinary not-found and does not retry, but does not label an authorization denial; if the live answer is 404 that distinction needs a decision);
- introspection returns `signed_access_token.isUserLevel`, `hub_id`, `user_id`, `scopes`;
- `DELETE /oauth/v1/refresh-tokens/{token}` deletes the refresh token and leaves issued access tokens valid for their 30 minutes;
- refresh-token rotation may or may not occur (both are handled; the new token is stored first);
- user-level apps cover the CRM calls the adapter makes; the properties API and bulk association reads are listed as unsupported at user level and are unconfirmed.

### What live qualification still needs

1. Two HubSpot apps: one account-level and one user-level (`isUserLevel: true`), with a redirect URI for the local callback and the read scopes only.
   Client ids and secrets are supplied through the deployment's secret store, never committed.
2. Two or more users on a HubSpot account with different CRM record access (for example one sees all deals, the other only deals they own or their
   team's), each authorizing the user-level app with their own login. Whether a developer test account supports extra users and record-level permissions
   is unconfirmed; if it does not, user-level isolation cannot be shown on that account and no claim of it is made.
3. An account administrator connects the account-level app; each of the two users connects the user-level app.
4. A separate, explicit write-scope consent for any write pass; until then write capabilities are not OAuth-qualified.
5. For `minimum_scope_qualification`: a reduced-scope ladder, per service key and per OAuth app.
6. HubSpot's answer on unattended execution with a user-level token, customer-deployed instances, service identities, and whether the deal-to-cash
   Mission counts as an "AI connector". The answer decides whether service keys may ever be enabled for commercial AI workflows.
7. Legal review of the open data-use questions (whether retained ids and digests are Customer Data, whether a one-hour session cache is reasonable,
   whether a model provider is a third party).

Until those exist, treat every statement about HubSpot user-level behaviour as the design's intent, not as observed fact.
