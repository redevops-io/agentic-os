# HubSpot authorization: what HubSpot's terms require of an AI connector, and what ours does

Read 2026-12-12 from HubSpot's own pages (URLs and dates below). This is an engineering reading of public documents, **not legal advice**
and not a statement by HubSpot. Anything not found in a primary source is marked **UNCONFIRMED**. Nothing here is evidence about a customer
tenant: no portal ids, tokens or record content appear in this file.

Status values: **MET** (the design meets it and a test or the code shows it), **NOT MET**, **UNKNOWN** (not verified, or the source is silent).
A fourth value appears after the 2026-12-12 user-level work: **MET IN CODE, NOT LIVE** (implemented and shown by offline tests against a stateful
fake HubSpot; no HubSpot call has confirmed that the real service behaves the same). It is never read as MET: nothing in this file is live-qualified
for OAuth or user-level access until the checks in `hubspot-live-evidence-2026-12-12.md` ("NOT live-qualified") have run. `commercial_eligibility`
stays UNKNOWN on every HubSpot row regardless.
"Design" below means `agentic_os/integrations/hosted_oauth.py` (`KNOWN_OAUTH["hubspot"]`: one ReDevOps-registered OAuth app, read-only default
scopes, tokens held by reference in the credential broker) and the `HubSpotAdapter` in redevops-connectors, which accepts either an OAuth access
token or a pasted private-app / service-key token. The only live evidence so far
([`hubspot-live-evidence-2026-12-12.md`](hubspot-live-evidence-2026-12-12.md)) used a **service key holding every scope** on a developer test
account. It proves the adapter's REST calls work. It is not evidence of authorization compliance.

## 0. What changed (user-level authorization, 2026-12-12)

The design adopts user-level OAuth as the **primary** authorization mechanism for interactive AI-enabled HubSpot workflows, and service keys only for
technical testing and permitted unattended non-AI work. Implemented, offline (no HubSpot call was made):

- **Authorization mode on the connection**: `USER_LEVEL_OAUTH` (default), `ACCOUNT_OAUTH`, `SERVICE_KEY`
  (`agentic_os/integrations/business/hubspot_authz.py`, enforced before any HubSpot call by `HubSpotAccess.authorize()`; the connectors package has
  the matching `AuthMode`). Workload kinds: `INTERACTIVE_AI` (the default for a Mission), `UNATTENDED_NON_AI`, `TECHNICAL_TESTING`. An AI-driven
  interactive Mission is served by `USER_LEVEL_OAUTH` only; a service-key or account-level principal is refused with a stated reason, and no request is
  sent. A service key is admitted for technical testing only on an attested test account, and for unattended non-AI work.
- **OAuth in the connector** (`redevops_connectors/providers/hubspot_auth.py`): authorization code with PKCE (S256), one-shot state bound to the person,
  refresh on TTL (30 minutes, 60 s skew; never on a 401), refresh-token rotation (the new refresh token is stored before the new access token is used),
  introspection on connect (mode, portal and scopes must match what was asked), revoke (v1 DELETE), per-person credential by reference through the
  existing `SecretResolver`. Access token in memory only; no token is printed or returned.
- **Effective principal** (the person plus the agent acting for them) travels through the native path (`DataUseContext.authorization`, the executor,
  the write journal, `WritebackOutcome.identity`) and the governed MCP bridge (`CallContext.agent`, `McpReceipt.agent`, `principal_bound` servers called
  only with the calling person's own transport). It is built from the existing `AuthenticatedPrincipal` / `GatewayPrincipal`; nothing new was invented.
- **No fallback**: a 401, 403, insufficient-scope or record-not-visible answer is returned as `authorization_denied` and is never retried with an
  account-level token, a service key or another person's token. The adapter holds one credential and has one place that builds the header; tests count
  which credential every call used.
- **Principal-scoped data** (`hubspot_principal_store.py`): cached records, retrieved context, derived artifacts and receipts carry the person and the
  access basis (mode, portal, HubSpot user, scopes, record scope). Served only to the same person or to one whose access is provably equal or greater
  (same portal, both user-level, record scope "all", a superset of scopes); unknown access covers nobody. Receipts hold ids and digests only.
- **Disconnect and deletion** (`hubspot_lifecycle.py`): write-ahead journal on the kernel `EventStore`; revoke the refresh token, delete the stored
  credential, purge cached and derived data, then a digest-sealed deletion receipt. Idempotent, restart-safe, verifiable (tested with a crash at every
  step boundary). The connection is unusable from the moment the request is recorded.
- **Learning stays disabled**: the provider policy still denies adaptive learning, training and cross-customer learning for every HubSpot capability and
  for anything derived; a test asserts it. The registry rows still say `commercial_eligibility: UNKNOWN`, `oauth_qualification: NOT_QUALIFIED`,
  `minimum_scope_qualification: NOT_QUALIFIED`.

Where a row of section 2 moved, its status column says so; the original reasoning is left in place.

## 1. Summary

1. **A broad service key cannot meet HubSpot's AI-connector rule.** HubSpot's Marketplace rules say an app "where an AI interprets natural
   language and decides which CRM actions to take must enforce user-level permissions ... Standard OAuth tokens are not sufficient for this
   purpose. The underlying token must enforce what the user is permitted to do in HubSpot." A service key is not even an OAuth token, is "not
   tied to an individual employee", and carries one fixed scope set for the whole account.
2. **Plain OAuth is not enough either.** HubSpot states that "access tokens reflect the scopes requested from the app and do not reflect the
   permissions or limitations of what a user can do in their HubSpot account." What it asks for is a **user-level app** (`isUserLevel: true`,
   platform version 2026.09, OAuth only), or the HubSpot MCP server, whose requests "act as that user".
3. **Our current hosted Connect is account-level OAuth.** It is better than a service key (consent screen, read-only scopes, revocable) but
   it would not satisfy the AI-connector rule if we list on the HubSpot Marketplace or present the product as an AI connector. It also has
   no PKCE, no per-user token binding, and no disconnect-time revocation or deletion that we have verified.
4. **Service keys are not forbidden by the Developer Terms we read**, and HubSpot itself points unattended system-to-system work at "a service
   key or an app's access token". So a customer-created, narrowly scoped key for a deterministic, non-AI-decided sync in the customer's own
   account is a defensible position (UNCONFIRMED by HubSpot in writing). It is not a defensible default for an AI agent that chooses actions.
5. Decision: section 5.

## 2. Requirement matrix

| # | Requirement | Source (quoted) | How the design meets it | Status |
|---|---|---|---|---|
| 1 | Express permission per customer, only to the extent authorized | Developer Terms C.1: "You must obtain express permission from each Customer before You access their HubSpot Accounts or Customer Data. You agree only to retrieve or access Customer Data to the extent authorized and consented to by the Customer." | OAuth consent screen is the customer's express act and lists scopes; read-only default. Pasting a service key is also an act by the customer but records no scope consent we control. Whether a consent record (who, when, which scopes) is stored: not verified. | OAuth: MET in design, consent record UNKNOWN (the connection record keeps person, mode, portal, HubSpot user, scopes and time; no consent text). Service key: UNKNOWN |
| 2 | Third-party sharing needs separate express permission | C.1: "You must also obtain express permission from each Customer before You share their data with any third parties." | A model provider in the chain is a third party. Which providers a deployment uses and what each retains is deployment-specific; we make no blanket claim about provider retention or training. | UNKNOWN |
| 3 | No AI/ML training on Customer Data or Content | B.8: "You must not use Customer Data or Content to train, fine-tune, improve, or otherwise develop any artificial intelligence or machine learning model ... except that you may train or fine-tune a model solely on a single Customer's Customer Data, for the exclusive benefit of that Customer, provided (a) that Customer has given you express permission ... and (b) you do not use Customer Data or Content from any other Customer ..." | The connector reads and writes through the REST API and does not train; the live pass sent no HubSpot data to any model or log sink. No technical control prevents a deployment from putting HubSpot data in a training set; it is a policy. Includes "calibrate model behavior" and "generate labeled data": evals built from customer CRM data are in scope. | MET (connector); UNKNOWN (deployment-wide enforcement) |
| 4 | Agents are in scope of the same terms | Developer Terms preamble: "any use or offering of agents or agentic features by your Solution must also adhere to these Terms." Changelog 2026-05-04: "agents don't exist in a legal grey area." | Treated as binding. | MET (acknowledged) |
| 5 | Do not keep data longer than needed or lawful | A.6 (Permitted Uses): "Do not store Content or Customer Data for longer than You need to or are legally able to." B.6: "You must not cache or store any Content or Customer Data other than for reasonable and lawful periods in order to provide your Solution." | Reports and receipts are designed to hold ids, counts and statuses, not record content. Update: cached records, context and derived artifacts live only in the principal-scoped store, session retention (default TTL one hour, `check_persist` at class `session`), and a derived artifact is refused by the policy as written (`derived_aggregated_data` UNKNOWN). | MET IN CODE, NOT LIVE; whether a session TTL is a "reasonable and lawful period" is still an open legal-review question |
| 6 | Delete on request or end of relationship, tokens included | E: "If a Customer ends their relationship with You or requests You to delete their data, you must promptly delete all their Content and Customer Data, including all tokens, in accordance with applicable law." D: "If a Customer stops using your Solution, You must delete their data." | Built: `DisconnectLifecycle` revokes the refresh token at HubSpot (v1 DELETE), drops the access token locally, deletes the stored credential, purges cached and derived data for that person and connection, and seals a deletion receipt; idempotent and restart-safe (crash tested at each boundary). Residual: HubSpot does not kill an access token already issued, so up to 30 minutes remain; the receipt records the time. Retained, ids and digests only: the write journal, data-use receipts, authorization decisions, approval records, the deletion receipt (listed in the receipt; whether an id or a digest is "Customer Data" is an open counsel question). | MET IN CODE, NOT LIVE (the fake HubSpot, not the real DELETE, was exercised) |
| 7 | Keep issued credentials confidential | D: "You will keep all Developer Credentials that we issue to You confidential and not make them publicly available or disclose them to third-parties." | Secrets are held by reference (`CredentialRef`), resolved at call time, redacted from errors; a test guards that no credential reaches a report or receipt. Vault holds the deployment's OAuth client secret. | MET |
| 8 | Do not store HubSpot account passwords | B.4: "You will not collect, store, or share HubSpot Account passwords." | No password flow exists. | MET |
| 9 | Use OAuth 2.0 | Developer Policy B: "In order to be considered eligible for any benefits from HubSpot, you must use OAuth 2.0". Marketplace listing: "your app must use OAuth as its sole authorization method." Usage guidelines: "all apps must use HubSpot's OAuth protocol directly, or use your app's static auth token if you're building an app installed in a single account." | Hosted Connect is OAuth. The adapter also accepts a service-key token, now only through an explicit `SERVICE_KEY` authorization mode that policy admits for technical testing and unattended non-AI work. | OAuth path MET in code, NOT LIVE; service-key path NOT MET for any marketplace listing and for "benefits" under the Policy, and not enabled for commercial AI workflows |
| 10 | Request only needed scopes; use every scope requested | Developer Policy C: "You will not request, use scopes, or permissions not required for your Application and/or Integration's functionality." Marketplace: "only request scopes your app needs"; "Your app must use all of the scopes that it requests during installation. Scopes that are not used must be removed." | Default connect requests five read scopes plus two optional; write scopes are a separate consent. The service-key evidence used a key holding read and write scopes for deals, contacts, companies, line items, invoices, commerce payments, quotes and the deals/invoices schemas; the minimum per capability is **not** established. | OAuth default: MET in design. Service-key evidence: NOT MET (reduced-scope ladder pending, see the qualification plan) |
| 11 | AI connectors must enforce user-level permissions | Marketplace listing requirements: "AI connectors: if your app is an AI connector - an app that primarily connects HubSpot to external generative AI tools - it must require user-level permissions by setting access to user-level or be built with HubSpot's MCP Server." Marketplace restrictions: "apps where an AI interprets natural language and decides which CRM actions to take must enforce user-level permissions, i.e. that the app can only access data the specific HubSpot user has permissions to see. Standard OAuth tokens are not sufficient for this purpose." | Not met: the hosted app is account-level (no `isUserLevel`); a service key is account-wide. Exempt only for "apps with a static, pre-defined data sync that happens to use AI upstream". Whether the deal-to-cash Mission is that kind of sync (deterministic reads; model only proposes; writes need exact-action approval) is a question for HubSpot (section 6). Update: a user-level app connection (`USER_LEVEL_OAUTH`) is now implemented and is the only mode an interactive AI Mission may use; service-key and account-level principals are refused by the gate. | Code: MET IN CODE, NOT LIVE (no user-level app exists yet; two-user isolation shown against a fake only). Listing/presenting as an AI connector: UNKNOWN until the live run; private deployment: UNKNOWN |
| 12 | Account-level token does not mirror the user's permissions | Working with OAuth: "if a user has permissions to view only owned contacts but authorizes a request for the `crm.objects.contacts.read` scope, the resulting access token can view all contacts in the account and not only those owned by the authorizing user." | An agent acting for user X with our account-level token can surface records X could not open in HubSpot. Update: account-level OAuth is refused for an interactive AI Mission; with a user-level token HubSpot, not this platform, decides visibility (fake: user 1 sees all deals, user 2 only the deals they own; a not-visible deal is a 403 that is never retried with another credential). Whether the real service answers the same is what the live run must show. | MET IN CODE, NOT LIVE |
| 13 | Attribution of actions to a person | User-level access: "any user who installs your app will have their actions annotated with `[User] via [app name]` in HubSpot's app audit logs." | Only user-level tokens give this. Our own receipts record the approving principal, the agent and the mode, and the executor refuses a result whose reported identity differs from the authorized one; HubSpot's own log annotation `[User] via [app]` has not been observed. | Our side: MET IN CODE. HubSpot's side: UNKNOWN until observed live |
| 14 | Use only documented interfaces | Developer Terms A.2: "You may only access those Developer Tools for which we provide documentation ... If You use undocumented interfaces ... then you do so at your own risk". | The live pass called `POST /oauth/v2/private-apps/get/access-token-info` with a service key; its docs cover legacy private apps only. Not used by the adapter. Do not ship it. | UNKNOWN for that call; adapter itself uses documented CRM endpoints |
| 15 | Test accounts only for testing/building | Developer Terms section 3: "The Developer Account is not meant to be used for any other purpose other than for testing or building your Solution." | All live work is on one developer test account with synthetic `RDO-` records. | MET |
| 16 | No credential/token brokering as a product | Marketplace restrictions: not eligible, "apps with a primary commercial offering of storing, managing, or distributing end-user OAuth tokens or API credentials on behalf of third-party developers." | Our product is the Mission, not a token service. Hosted Connect for third-party developers would approach this. | UNKNOWN |
| 17 | MCP route: no third-party MCP connectors in the Marketplace | MCP listing requirements: "Third-party connectors (for example, a partner building a connector to another company's MCP server) are not permitted at this time." | We would not list an MCP component. Using HubSpot's remote MCP server through a custom MCP connector for our own agent is documented ("You only need to create a connector if you're building your own agent or MCP client"). | Not applicable unless we choose that route |

## 3. OAuth facts that shape the architecture

| Topic | Fact | Source / status |
|---|---|---|
| App kinds | Apps are project-based, created with the HubSpot CLI. `distribution` is `marketplace` or `private`. `auth.type` is `oauth` or `static`. Static-token apps install in one standard account plus up to 10 developer test accounts. Private OAuth apps install in up to 10 allowlisted accounts (test accounts not counted). Marketplace OAuth apps: 25 installs before listing, after the AUP is signed; "Until the AUP is signed, you won't be able to install your app in accounts other than developer test accounts." Listing needs at least three active installs from unaffiliated production accounts. | Manage apps in HubSpot; App listing requirements |
| Test account install | Developer test accounts can install an unlisted app (see the AUP sentence above). Whether a private OAuth app needs the test account on its allowlist: **UNCONFIRMED**. Where the app lives: in a standard account's Development area, not in the test account: **UNCONFIRMED** whether it can live in the test account itself. Developer test accounts expire after 90 days without API calls; an OAuth token from an app in the same developer account can renew them (not earlier than 30 days before expiry). | Account types |
| Who may install | Super Admin, or a user with the Marketplace access permission plus the scope groups the app asks for. | Manage apps in HubSpot |
| Redirect URIs | At least one, maximum 20, HTTPS required, "The only exception is that `http://localhost` is allowed for testing"; a domain, not an IP address. | App configuration; Working with OAuth |
| Authorize / token | `https://app.hubspot.com/oauth/authorize`; `POST https://api.hubspot.com/oauth/v3/token` (form body, not query). Required scopes must all be in `scope`; `optional_scope` entries are dropped when the account lacks them, so read the granted scopes from the token response. | Working with OAuth; OAuth v3 guide |
| Token lifetime | Access token "expires after 30 minutes" (`expires_in` 1800). Refresh token: "long-term"; any expiry is **UNCONFIRMED**. | OAuth v3 guide |
| Refresh | `grant_type=refresh_token` to the same endpoint. Usage guidelines: "Apps are responsible for storing time-to-live (TTL) data and refreshing user access tokens ... `Unauthorized (401)` requests are not a valid indicator that a new access token must be retrieved." Refresh on TTL, not on 401. | Usage guidelines |
| Refresh failure | `400` with `"error": "invalid_grant"`, `"status": "BAD_REFRESH_TOKEN"`, "refresh token is invalid, expired or revoked". | OAuth v3 guide |
| Introspection | `POST /oauth/v3/token/introspect` returns `active`, `hub_id`, `user_id`, scopes, `expires_in` and `signed_access_token.isUserLevel`. | OAuth v3 guide |
| Revocation | v1 guide: "you can delete the refresh token by making a `DELETE` request to `/oauth/v1/refresh-tokens/{token}`. This will only delete the refresh token. Access tokens generated with the refresh token will not be deleted. Additionally, this will not uninstall the application." A v3 revocation endpoint: none found (**UNCONFIRMED**). A user can uninstall the app, and a Super Admin can uninstall it for specific users (stated for MCP connectors). Consequence: after a revoke, an issued access token can live up to 30 minutes. | OAuth v1 guide; custom MCP connector |
| Insufficient scope | Our adapter parses `403` with `errors[].context.requiredGranularScopes` and category `MISSING_SCOPES`. HubSpot's reference pages did not state the shape; it is observed in community reports and our synthetic fixtures. To be recorded live by the qualification harness. | **UNCONFIRMED in primary docs** |
| PKCE | Required by HubSpot's MCP server (S256). For ordinary OAuth apps the pages read do not mention it: **UNCONFIRMED** whether it is supported or ignored. | Remote MCP server; custom MCP connector |
| User-level apps | `isUserLevel: true` in `app-hsmeta.json`; `platformVersion` `2026.09`; HubSpot CLI 8.15.0; OAuth only; "existing apps using account-level access cannot currently be migrated"; no webhooks, serverless functions, workflow actions or agent tools. Announced generally available 2026-09-15; the docs page and the changelog were not fully consistent about beta status when read. Permissions are "computed at runtime from who is using the app, not who installed it." | User-level apps; Fall 2026 spotlight; App governance post |
| User-level API coverage | CRM objects used by our adapter (deals, contacts, companies, line items, invoices, commerce payments, tasks, notes) are listed. Pipelines: read only. Associations: create-one and read-on-a-record supported; "All bulk operations ... do not yet support user-level access". The properties API is **not listed**. So `crm.property.read` and the batch association read used for invoice-payment links (`/crm/v4/associations/invoices/commerce_payments/batch/read`) are probably unsupported at user level (UNCONFIRMED until tried). | User-level apps |
| Service keys | Replace legacy private apps for "account-level, system-to-system integrations"; created by a Super Admin or a user with Developer tools access; scoped; rotation with a 7-day overlap; "API access is not tied to an individual employee"; a key can only receive scopes its creator holds; no webhooks. Status was "public beta" in the Feb 2026 changelog and described as available in the docs; read as UNCONFIRMED. HubSpot disabled creation of new legacy private apps on 2026-09-28 (accounts created from that date) and 2026-10-26 (older accounts) and points that use at service keys. | Service keys docs and changelog |
| Limits | Service keys and privately distributed apps share the private-app limits; publicly distributed OAuth apps have their own. Marketplace certification: error responses under 5% of daily requests. | Usage guidelines |

## 4. How this maps to our capabilities

The adapter implements 12 capabilities. At user level, the ones using non-listed endpoints need a check before we promise them:
`crm.property.read` (properties API) and `commerce.invoice.read` payment links (bulk association read). The qualification harness records
both against a user-level test app. All write capabilities (`crm.deal.update`, `crm.task.create`, `commerce.invoice.draft.create`,
`crm.contact.upsert`, `crm.note.create`) are on listed objects, so they would run as the approving user's own permissions.

## 5. Decision

**Recommended architecture**

1. **Per-user OAuth through a user-level app** (`isUserLevel: true`) is the default and the only mode we describe as meeting HubSpot's
   AI-connector expectations. Each connecting person authorizes with their own HubSpot identity; the platform binds the refresh token to that
   person (`user_id` from introspection) and a given agent session uses the token of the person it acts for, never a pooled token.
2. **Least-privilege read scopes by default**: the five read scopes already in `KNOWN_OAUTH["hubspot"]`, the commerce-payments and deals-schema
   scopes as optional. No write scope in the default consent.
3. **Writes only by a second, explicit consent plus an exact-action approval**: write scopes are requested as separate optional scopes the
   user can untick, and every write still passes the existing executor gates (exact proposal, approval, independent read-back). Because the
   token is the user's, HubSpot's own permissions and audit log (`[User] via [app]`) apply on top.
4. **Tokens by reference.** Access token in memory only; refresh token in the credential broker under a per-user ref; refresh by TTL (30
   minutes), not by 401; the OAuth client secret in the deployment's secret store. Never in logs, receipts, prompts or evidence.
5. **Disconnect = revoke + delete**: delete the refresh token at HubSpot (v1 endpoint), drop the stored credential, purge cached HubSpot
   data, and write a receipt without content. Treat access tokens as live for up to 30 minutes after a revoke.
6. **No service key in customer deployments.** A service key is allowed (a) for our own test account, and (b) only if a customer
   chooses it for a deterministic, read-mostly, non-AI-decided sync in their own account, created by them, with the scopes our ladder
   shows a capability needs and nothing more, after legal review. It is never the default and never offered for agent-chosen actions.
7. **Marketplace route** needs: OAuth only, one public app id, only used scopes, AI-connector user-level access, three unaffiliated
   active installs, the AUP, and a clean 5% error rate. Private distribution (up to 10 allowlisted accounts) is available
   meanwhile.
8. **HubSpot MCP server as an alternative for interactive use**: "Requests made through the connection act as that user", with HubSpot-side
   permissions; but "the MCP server isn't designed for integrations that run without a signed-in user".

**What this changes in the code**: done (section 0): PKCE, per-person credential refs, TTL-based refresh with
rotation, a disconnect path, a retention rule, the authorization-mode gate. Not done: a second `KNOWN_OAUTH` entry for the user-level app in the
hosted Connect flow (`agentic_os/integrations/hosted_oauth.py` is unchanged; the connector's own `HubSpotOAuthClient` carries the flow until the apps
exist), a persistent store for `HubSpotConnection` records in the platform's credential broker (the connectors tests use an in-memory resolver), and
any registry flag: those stay as they are until the harness has run (`oauth_qualification`, `minimum_scope_qualification` NOT_QUALIFIED;
`commercial_eligibility` UNKNOWN).

**Item 6 above, restated after the user-level decision**: service keys are for technical testing (an attested test account) and for permitted
unattended non-AI workflows. They are not enabled for commercial AI workflows until HubSpot's requirements are clarified (the questions to HubSpot are still open).

## 6. Sources (all read 2026-12-12)

- Developer Terms, Last Modified May 4, 2026: <https://legal.hubspot.com/hs-developer-terms> (also served at `/developer-terms`)
- Developer Policy, Last Modified February 17, 2022: <https://legal.hubspot.com/hubspot-developer-policy>
- Changelog "Our Ecosystem Vision for the Agent Era & Updated Developer Terms", 2026-05-04: <https://developers.hubspot.com/changelog/our-ecosystem-vision-for-the-agent-era-updated-developer-terms>
- Marketplace restrictions (MCP and AI connectors): <https://developers.hubspot.com/docs/apps/developer-platform/list-apps/listing-your-app/marketplace-restrictions>
- App listing requirements: <https://developers.hubspot.com/docs/apps/developer-platform/list-apps/listing-your-app/app-marketplace-listing-requirements>
- MCP server listing requirements: <https://developers.hubspot.com/docs/apps/developer-platform/list-apps/mcp-server-listing-requirements>
- User-level access: <https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/user-level-apps>
- Remote HubSpot MCP server; custom MCP connector: <https://developers.hubspot.com/docs/apps/developer-platform/build-apps/integrate-with-the-remote-hubspot-mcp-server>, <https://developers.hubspot.com/docs/apps/developer-platform/build-apps/create-a-custom-mcp-connector>
- Working with OAuth; OAuth v3 token API; v1 token guide: <https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/oauth/working-with-oauth>, <https://developers.hubspot.com/docs/api-reference/legacy/authentication/manage-oauth-tokens>, <https://developers.hubspot.com/docs/api-reference/legacy/authentication/oauth-tokens/v1/guide>
- Manage apps; app configuration; account types: <https://developers.hubspot.com/docs/apps/developer-platform/build-apps/manage-apps-in-hubspot>, <https://developers.hubspot.com/docs/apps/developer-platform/build-apps/app-configuration>, <https://developers.hubspot.com/docs/getting-started/account-types>
- Service keys: <https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/account-service-keys>, <https://developers.hubspot.com/changelog/service-keys>
- Usage guidelines: <https://developers.hubspot.com/docs/developer-tooling/platform/usage-guidelines>
- Fall 2026 spotlight (2026-09-15) and "Build with confidence: app governance": <https://developers.hubspot.com/changelog/fall-2026-spotlight>, <https://developers.hubspot.com/blog/build-with-confidence-app-governance>

Earlier notes cite an "API Terms of Use" with clauses A.6, B.6, B.8 and C.1. Those clause numbers are in the current **Developer Terms**
(A.6 is item 6 of "Permitted Uses"); the old `/api-usage-guidelines` page returns 404 and the guidelines now live under the developer docs.

**Not confirmed from a primary source**: refresh-token lifetime; a v3 revocation endpoint; PKCE for non-MCP apps; the exact 403 body for a
missing scope on current API versions; whether a private OAuth app needs the test account allowlisted; whether an app can live inside a
developer test account; user-level support for the properties API and bulk associations; whether any HubSpot rule applies to a non-listed
private deployment; whether a service key is acceptable for a third party's customer deployment; the service-key beta status.
