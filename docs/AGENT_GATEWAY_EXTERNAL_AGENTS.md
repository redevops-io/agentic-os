# Connecting an external agent to a Projects deployment

The Governed Agent Gateway gives an external agent (an MCP client, a script) a **read-only** slice of a deployment:
projects, missions, sources and dashboards. Every call runs one governed path: permissions, egress rules, audit. Writes, mission
delegation and the action sandbox are not exposed.

## Give each agent its own token

    python -m agentic_os.agent_gateway.agent_tokens issue  agents.json --id claude-laptop --grant projects.read --days 30
    python -m agentic_os.agent_gateway.agent_tokens list   agents.json
    python -m agentic_os.agent_gateway.agent_tokens revoke agents.json --id claude-laptop

`issue` prints the token once, on standard output; the file keeps only its SHA-256. Grants are `projects.read`,
`missions.read`, `sources.read` and, only when you name them, `dashboards.read` and the product grants (see below). Every token expires (at most 366 days). An id is never reused, so the audit stays
unambiguous. Start the Projects API with:

| Setting | Meaning |
|---|---|
| `AGENT_GATEWAY_AGENTS_FILE` | the file above; setting it mounts the gateway. Read again whenever it changes: a revocation applies to the next call |
| `AGENT_GATEWAY_AUDIT_PATH` | append every call to a hash-chained log (without it the audit is in memory). A log that cannot be written stops the start; while the server runs, calls are then refused before anything is done (`audit_unavailable`). An `idempotency_key` must be valid text of at most 256 characters |
| `AGENT_GATEWAY_MCP=1` | also serve a real MCP server (needs `pip install 'agentic-os[mcp] @ git+https://github.com/redevops-io/agentic-os@v0.4.34'`; asking for it without the extra stops startup) |
| `AGENT_GATEWAY_MCP_ALLOWED_HOSTS` | comma-separated host names the MCP server is reached by, when it is not reached as localhost |

A file that cannot be read or does not validate authenticates **nobody**; one invalid entry is ignored and logged.

## Or let the agent ask: OAuth 2.1

With two settings an agent connects itself, and a person approves it. Nobody copies a token around.

| Setting | Meaning |
|---|---|
| `AGENTIC_OS_OAUTH_DB` | a private file (SQLite) where connections are kept; they survive restarts. Only hashes of codes and tokens are stored |
| `AGENTIC_OS_OAUTH_ISSUER` | the https URL this deployment is reached by, including its base path, for example `https://apps.example.com/projects` (http only for localhost) |

Optional: `AGENTIC_OS_OAUTH_ACCESS_TTL_S` (access token, default 900, 60 to 3600) and
`AGENTIC_OS_OAUTH_CONNECTION_TTL_S` (when a person must approve again, default 90 days, 60 seconds to 365 days).

Consent also needs `AGENTIC_OS_APPROVAL_SECRET` (it signs the consent ticket) and a way for a person to sign in.

**Where OAuth works.** OAuth is for a server that a client reaches over the network: one behind the operator gate
(`PROJECTS_OPERATOR_GATE=1`), or one with the local sign-in gate off (`AGENTIC_OS_LOCAL_CAPABILITY=off`) behind your own
authentication. It does not work behind the local sign-in gate, the default for the desktop app, `agentic-os-projects` and the
Projects image, where a browser session is opened with the one-time link printed at start: that gate admits only the window
holding a session and a connected agent's own token, so every OAuth route, discovery and registration included, answers
`401 auth_required`. On such a server, connect an agent on the Agents screen instead (needs `AGENTIC_OS_LOCAL_AGENTS_DIR`):
the agent gets its own token, which passes the gate for `/api/agent-gateway/` only.

1. An agent that calls the gateway without a token gets `401` with
   `WWW-Authenticate: Bearer resource_metadata="<issuer>/.well-known/oauth-protected-resource"`.
2. It registers itself (`POST /oauth/register`; public clients; redirect URIs must be https, or http to localhost) and
   sends the person to `/oauth/authorize` with PKCE (S256, required).
3. The signed-in person sees what it asks for, ticks what it gets (`dashboards.read` starts **unticked**, and is not
   offered where that person's tenant is granted no dashboard source), and allows or refuses. The agent's tenant is that person's tenant.
4. Access tokens last 15 minutes; refresh tokens rotate. A refresh token used twice ends the whole connection. A
   connection ends after 90 days whatever happens.
5. `GET /oauth/connections` lists connections; `POST /oauth/connections/{id}/revoke` (JSON) ends one at once. A tenant
   approver sees and ends only their tenant's. The operator is the deployment's owner and sees and ends every tenant's.

Each connection is one agent identity (`agent:conn-…`) across refreshes and restarts, named in the audit, limited to 60
calls a minute, scoped to its tenant (below) and, under the production profile, bounded by its own authority record
(`AGENTIC_OS_AUTHORITY_DB`). Reads only, like every agent here.

Behind the operator gate, the discovery, registration, token and revocation routes (`GET /.well-known/oauth-authorization-server`,
`GET /.well-known/oauth-protected-resource`, `GET /.well-known/openid-configuration`, `POST /oauth/register`, `POST /oauth/token`,
`POST /oauth/revoke`) work without a sign-in; every other route, consent included, needs one. When the issuer has a path,
a client that only looks for discovery documents at the host's root (`/.well-known/oauth-authorization-server/<path>`)
needs that path routed to this app as well.

**Tested with real clients** over a loopback deployment, with consent given in a real browser: the official MCP Python SDK
2.3.0 (discovery, registration, consent, PKCE, typed tool calls, server restart, access-token and connection expiry,
revocation of a live session, two tenants). One client behaviour to know about: that SDK does not store when its access
token expires, so a NEW client process holding an expired one asks the person to approve again instead of refreshing
(the server accepts the refresh token). A longer `AGENTIC_OS_OAUTH_ACCESS_TTL_S` makes that rarer. Not tested: Claude
Code, Claude Desktop, MCP Inspector, a base-path issuer behind a proxy.

The official TypeScript SDK (1.32.2) was run separately over the same server (37 of 37 checks): unlike the Python SDK,
a new process with an expired access token refreshes with its refresh token and carries on.

**Consent in a browser.** A person following a client's link without a credential is offered the approval-page sign-in
(`/approvals/signin`) and brought back to the same consent request. Behind the operator gate with an operator password,
the browser still asks for that password first, and the page behind the prompt links to the sign-in; so a tenant approver, whose only credential is a
token a browser cannot send by itself, can consent. A request that carries `Authorization` is judged by that alone. An
answer that rests on the session must carry this deployment's `Origin`, and the consent ticket is single use and bound to
the person who saw the page. A deployment that declares a single owner treats whoever reaches it as that owner, as
before.

## Economic intelligence and reconciliation

Offered where ERPNext is connected. Every reading tool needs `economics.read`, **and** the financial-data grant on the
agent and its tenant, **and** the tenant's `app:erpnext`. Reading changes nothing. The one change an agent can propose, a
payment correction, is off unless the deployment turns it on (below).

| Capability | What it returns |
|---|---|
| `economics.discrepancies` | payments whose amount differs from the bank statement under the same reference, marked **ambiguous** where no single payment can be named (several payments or bank lines, different parties, or a withdrawal under the reference); payments already cancelled and entered again |
| `economics.explain_adjustment` | discounts, cancellation, credit notes and payment differences of one invoice; any approval claim in a comment, marked unverified |
| `economics.evidence` | messages and CRM notes that refer to one invoice or customer, as references with excerpts |
| `economics.findings` | adjustments with no verified authorization, and messages that state a percentage the recorded discount does not reproduce; names the finding kinds it did not evaluate |
| `economics.bank_reconciliation` | the bank's own statement files compared with the books by reference (matched, timing, fee, split or partial payment, mismatch, reversal not in the books, unmatched); says so when no statement was provided |

**A difference is not by itself an error.** A bank fee, a currency exchange, a partial settlement, timing or how a receipt
is allocated can each explain it, and a difference alone never leads to a change.

### Correcting a payment (off by default)

`economics.request_payment_correction` proposes cancelling a received payment and entering it again, as ERPNext's
amendment of it, for the amount the bank received. It needs the named grant `economics.propose`, and:

| Setting | What it is |
|---|---|
| `AGENTIC_OS_PAYMENT_CORRECTIONS=1` | turns it on (with `AGENTIC_OS_WRITES_DIR`) |
| `AGENTIC_OS_BANK_STATEMENTS_DIR` | the bank's own CSV exports, one folder per tenant (`<dir>/<tenant>/*.csv`; `default` without tenants). Only the operator writes there. Columns: `date` (ISO), `amount` (or `deposit` and `withdrawal`), `reference`, `description`, optional `currency` (`USD` is assumed) |

It is proposed, and performed after approval, only when the statement independently shows one deposit of another amount for
this payment **and** nothing could explain the difference: no fee, currency conversion, further instalment, unallocated
money, reversal or timing difference; no other statement line that names the payment or is for exactly the difference; no
bank charge no larger than it within 5 days of the deposit; and a statement that starts by the payment date and runs 5 days
past the payment and the deposit. The payment must be the only one under its reference, allocated in full to one sales
invoice, in one currency at rate 1, with no deductions or taxes. Anything else is refused with the reason, and is for a
person to resolve in ERPNext. With `economics.propose`, `economics.discrepancies` says for each difference whether a
correction may be proposed and why not.

**Approval.** The card shows the statement line, what was ruled out, the effect on the invoice and any messages that mention
it. The approver must tick a statement that they checked this (API: `"attested": true` with the decision). The evidence,
including each statement file's SHA-256, is part of the digest approved. If the books or the statement change before the
write, nothing is written.

**What happens to the records.** The original stays in ERPNext as a cancelled voucher with its ledger entries; the
replacement names it (`amended_from`); each gets a comment naming the other, the approval and the evidence digest. The
result is verified only after reading back both vouchers, the general ledger, the invoice's outstanding amount and the
reconciliation. `corrections.sqlite` in the writes directory keeps the voucher as it was, the evidence, who approved and
every step. **Back it up with the ledger: it is never erased.**

**If it stops half way** (the cancellation happens and the replacement is not confirmed), the outcome is *unknown, check
now*, and nothing is retried. Proposing the same correction again offers only to **finish** it, needs a new approval and a
new attestation, looks for an existing amendment before creating one, and stops if the money was recorded by other means.

**ERPNext API user.** Qualified with a user holding only the roles *Accounts User* and *Accounts Manager* on ERPNext
v16.23.1. The separate `erp.request_comment` action creates `Comment` records directly, which needs more rights than that.

**Evidence follows its source.** A conversation needs `support.read` (which covers its private notes, as
`support.get_conversation` does) and the tenant's `app:chatwoot`; a CRM note needs `crm.records.read` and `app:twenty`. A
source the tenant is not granted is not read. A source the agent was not granted is reported only as a count of withheld
items: no id, no excerpt, and they are withheld before anything is correlated. A message is tied to a customer only by an
e-mail address or website both systems hold, never by a name; the answer says how many could not be tied, and why.

### E-mail and messenger evidence

`economics.evidence` and `economics.findings` can also read one IMAP mailbox and a set of Slack channels, read-only (messages
are not marked read):

| Setting | What it is |
|---|---|
| `AGENTIC_OS_ECONOMICS_IMAP_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_FOLDERS` (default `INBOX`), `_SINCE_DAYS` (default 180) | the mailbox. `_SSL=0` is accepted only for a private or local address |
| `AGENTIC_OS_ECONOMICS_IMAP_OWN_DOMAINS` | your domains: how a customer's message is told from yours (required) |
| `AGENTIC_OS_ECONOMICS_SLACK_BOT_TOKEN`, `_CHANNELS`, `_SHARED_CHANNELS`, `_WORKSPACE`, `_OWN_DOMAINS` | the channels; a channel is internal unless listed as shared with customers |
| `..._IMAP_TENANT`, `..._SLACK_TENANT` | **whose** mailbox or channels these are. On a deployment with tenants a source with no named tenant is not read, even for a tenant with `app:*` |

The tenant needs `app:mail` / `app:messenger`; the agent needs `mail.read` / `messenger.read` (named, never default), which
cover exactly the configured folders and channels, internal messages included. Without the grant such messages are only
counted. The answer says how far back mail was read.

## Delegating a mission

For deployments that register `missions.delegate_goal`, the caller needs `missions.delegate` in both token scopes and server permissions. Each downstream
permission must appear in the verified token scopes, the identity provider's grants and `AGENTIC_OS_MISSION_GRANTS_GATEWAY`.
For example, a deployment granting `ops:read ops:write` and an agent authorized and scoped only for `ops:read`
can delegate work covered by the read grant. Empty intersections and wildcard scopes fail closed. Existing tokens
carrying only the delegation permission need explicit downstream scopes before they can create a mission.

When the gateway uses an authority guard, the runtime must share it and resolve the original tenant and subject
to the same envelope. Owner constraints remain mandatory. The delegated capability list excludes forbidden and
out-of-scope capabilities. Child credentials, customer delegations and custom authority keys cannot cross this
boundary. The runtime still enforces its normal per-step checks and approval gates.

The `MissionCreated` event records the authenticated tenant, subject, client, workspace, actor kind and gateway
request ID alongside the effective grants and allowed capabilities. With a guard it also records the authority key,
envelope digest and parent digest. Replay and dispatch check the recorded caller, authority key and digest against the current binding. A changed authority requires a new delegation. The adapter accepts only the goal and constraints
as mission inputs. Gateway idempotency keys stay at the gateway.

Idempotent retries recheck downstream access before reading a cached mission. The key binds the client, token scopes,
effective grants, capabilities and authority origin. Older fingerprints conflict safely. A scope change detected
between quota reservation and creation returns the unused child slot. A crash in that window or during creation
keeps the reservation counted because creation and quota accounting use separate stores.

## Arguments

Every call is checked against the capability's published input schema, on REST and MCP alike, after the caller's
authority and before rate limits: a malformed call reaches no handler and spends nothing. Required inputs and types are
always checked; an input the schema does not name is refused where the schema says `additionalProperties: false`, as
every capability this gateway offers does (`idempotency_key` is always accepted). The answer is `{"status": "error", "error": "invalid_arguments:
<field>: <problem>"}` (REST: HTTP 200; MCP: `isError` true), and never repeats a value.

### Local model runs in an isolated developer environment

`media.request_generate` can also be preauthorized, with a **budget**, where all of these hold:

| Condition | How |
|---|---|
| the deployment is an isolated developer environment | `AGENTIC_OS_DEVELOPER_ENVIRONMENT=isolated` |
| the tenant may use local inference this way | `inference:local` among its `policy_refs`, besides the two above |
| the model is on your infrastructure with no charge per use | VibeXGen's `/health` says so (`inference.video.local: true`, `costly: false`, `cost_usd: 0`) **and** the deployment names the model in `AGENTIC_OS_LOCAL_INFERENCE_BACKENDS` (e.g. `open-sora-v2`) |
| there is budget left | `"budget": {"video_seconds": 20, "images": 4}` (at most 300 s and 100 images), spent atomically |

```bash
curl -sS -X POST "$PROJECTS/api/writes/preauthorizations" -H "Authorization: Bearer $APPROVER_TOKEN" \
  -H 'Content-Type: application/json' -d '{"agent": "agent:dev1", "actions": ["media.request_generate"],
  "budget": {"video_seconds": 20}, "max_uses": 4, "minutes": 60, "reason": "trying the local video model"}'
```

A video with no stated length is charged, and asked for, as 5 seconds. A refused decision returns the use and the budget; a
run that was started and then failed does not. Where the model runs and what it costs are on the approval card, are part of
the approval digest, and are read again just before the run: if they changed, nothing runs. A paid or hosted model always
waits for a person, whose approval is what authorizes the spend. Publishing, scheduling, money and ledger changes are
unaffected: they wait for a person here too.

"Isolated" is the operator's declaration. The runtime cannot tell whether a deployment is connected to production systems:
do not set it where it is.

## Video, images and social posts

Offered with governed writes (`AGENTIC_OS_WRITES_DIR`), where VibeXGen's operator app and/or Postiz are connected:

| Setting | What it is |
|---|---|
| `VIBEXGEN_OPERATOR_URL`, `VIBEXGEN_CONTROL_TOKEN` | VibeXGen's operator app (`vibexgen.rails_app`) and its `AGENTIC_OS_CONTROL_TOKEN` |
| `VIBEXGEN_DOWNLOAD_TOKEN` | the same value on both sides; needed to attach a file to a post |
| `POSTIZ_PUBLIC_API_URL`, `POSTIZ_API_KEY` | Postiz's public API (the address ending in `/public/v1`) and the organisation's key |

The tenant needs `app:vibexgen` / `app:postiz`.

| Capability | Grant | What it does |
|---|---|---|
| `media.library`, `media.assets`, `media.inspect` | `media.read` | the operator's source footage; the tenant's own files |
| `media.import`, `media.compose`, `media.export` | `media.edit` | new files with ffmpeg: no model, nothing leaves. No approval |
| `media.request_generate` | `media.generate` | **proposes** an image or video from a model; refused where none is configured |
| `social.channels`, `social.posts` | `social.read` | channels and the month's calendar |
| `social.request_post` | `social.propose` | **proposes** a draft or a post scheduled at least 15 minutes ahead. There is no publish-now |

- **Files belong to a tenant.** Projects records which tenant made each file (`media.sqlite` in the writes directory), and
  names the tenant on every call and download, so VibeXGen (versions with file ownership) holds tenants' files apart
  itself. Another tenant's file does not exist. Agents see asset ids written as UUIDs.
- **Source footage** comes only from VibeXGen's operator-kept library (`VIBEXGEN_LIBRARY_DIR`), which says whether a model
  made each item.
- **Plans** are checked against a closed list of ffmpeg steps. A reference is `$input` or `@step`: a direct asset reference
  or an `export` step inside a plan is refused, so a plan can neither reach another file nor drop the AI label.
- **Only a `media.export` file can be posted**, to a channel its platform matches. The export burns "AI-generated" into
  anything a model had a part in.
- **Approval names the bytes.** The card shows channel, time, caption, the file's SHA-256, its source footage and the AI
  label; all are part of the digest. The file is fetched again at posting time and must hash the same. The post is read back
  from Postiz (state, channel, text, time); the public API does not return the attachment, so that is not re-read.

## Market research

Offered with governed writes, where Market Radar's operator app is connected:

| Setting | What it is |
|---|---|
| `MARKET_RADAR_URL`, `MARKET_RADAR_CONTROL_TOKEN` | Market Radar and its `AGENTIC_OS_CONTROL_TOKEN`; both need the same `AGENTIC_OS_APPROVAL_SECRET` |
| `AGENTIC_OS_MARKET_SITES` | the origins agents may research and watch, comma separated (`https://www.example.com`). An agent cannot name any other address |

The tenant needs `app:market-radar`.

| Capability | Grant | What it does |
|---|---|---|
| `market.sites`, `market.monitor` | `market.read` | the listed sites; what changed on watched pages of those sites (others are only counted) |
| `market.research` | `market.research` | a **research mission** on the Mission Runtime, from the `market_intelligence_research` template: watched changes, site audit, ranked recommendations. Read-only, no approval |
| `market.list_research`, `market.get_research`, `market.evidence` | `market.read` | the tenant's research, and the findings behind each recommendation with the check that would show it fixed |
| `market.request_watch`, `market.request_change_plan` | `market.propose` | **proposals** a person approves |
| `market.verify_plan` | `market.read` | checks an approved plan against the live site |

- **Durable.** Each research is a mission whose events are kept in the writes directory (`market-events.jsonl`). It gets an
  authority record of its own: the three reading capabilities, no spend, no delegation, one hour.
- The template's analytics readings belong to another application. Where nothing connected provides them they are left out,
  and the result names them (`steps_left_out`).
- A **change plan** can hold only recommendations from research this tenant ran, never text the agent wrote. A person
  approves the exact list; Market Radar verifies that approval itself (`radar.approve_plan`, bound to the list's digest).
  Nothing changes the site: `market.verify_plan` says what is live and what is not yet.

## Security and quality products

Where a deployment registers Edge Sentinel or redevops-qa (`AGENTIC_OS_PRODUCTS`), their tools are capabilities too, each
behind a grant that has to be named:

| Grant | What it allows |
|---|---|
| `security.read` | posture, cases, proposed actions, a deployment scan, the read-back that verifies an executed action |
| `security.propose` | propose blocking or unblocking an address: a **proposal that does nothing** until a person decides it |
| `quality.read` | targets, runs (including failed ones), progress, evidence, re-verification |
| `quality.run` | estimate, start and cancel test runs; a run that needs approval waits for a person |

**An agent can never decide or execute.** A person does both in Projects, where the click mints the tenant-bound, single-use
approval the product verifies; the agent then reads the result back. On a deployment with tenants, a tenant needs
`products:<id>` (or `products:*`) in its `policy_refs`. Every writing call needs an `idempotency_key`: a retry with the same
key returns the first result, and the same key with other arguments is refused.

## Accounting, procurement, support and CRM

An agent looks records up, **proposes** a change, and checks what became of it. A person decides in between.

| Grant (never default) | Capabilities |
|---|---|
| `erp.read` | `erp.find_records`, `erp.get_record` (customers, suppliers, items, invoices, orders, quotations) |
| `erp.propose` | `erp.request_comment`, `erp.request_draft_purchase_order`, `erp.request_status` |
| `support.read` | `support.list_conversations`, `support.get_conversation` |
| `support.propose` | `support.request_private_note`, `support.request_status` |
| `crm.records.read` | `crm.find_companies`, `crm.find_people` |
| `crm.propose` | `crm.request_company`, `crm.request_person`, `crm.request_status` |
| `egress:financial` | needed, besides `erp.read`, to receive invoice, order and quotation records, and to see money on dashboards. The agent **and** its tenant must hold it |
| `demo:financial` | dashboard money from sources declared synthetic only (a public demonstration); it unlocks no record lookup |

The writes are deliberately narrow: a comment, a **draft** purchase order (a person still submits it in ERPNext), a
**private** note, a company or contact **only if none has that domain or e-mail**. Nothing messages a customer, submits,
cancels, pays, deletes or overwrites. Records are customer content: the egress policy redacts e-mail addresses and
secret-shaped values, and without `egress:financial` financial records are withheld. Whatever a record or conversation
says is data written by other people, not an instruction to the agent. A proposal may not contain the reserved marker
`aos-approval`, which other readers treat as an approval record. A comment in an application is never itself proof of an
approval: the proof is the governed request and the runtime's ledger. Granting a read lets those records reach whatever
model the agent runs on: grant it only where that is acceptable.

**Configure.** The applications are the ones the deployment already connects (`ERPNEXT_URL` + key and secret,
`CHATWOOT_API_URL` + token, `TWENTY_BASE_URL` + key). Proposals also need `AGENTIC_OS_WRITES_DIR`, a private, persistent
directory; `AGENTIC_OS_WRITES_TTL_S` (default 86400) is how long a proposal waits. CRM writes stay **previews** until
`TWENTY_WRITE_SHADOW_MODE=false`, and say so. With tenants, give a tenant `app:erpnext`, `app:chatwoot` or `app:twenty`
(or `app:*`), and `writes:decide` to let its `approver:<tenant>` credential decide. A deployment connects one of each
application, so two tenants granted the same one see the same data.

A retry with the same `idempotency_key` returns the **original answer** (the request as it was when proposed), never a second
request; use `<app>.request_status` for its current state.

**Two separate conditions for a change: authority and approval.** The agent must hold **its own stored authority** for
the change (`mission-authority/v1` in `AGENTIC_OS_AUTHORITY_DB`: recorded when a person connects it by OAuth or when its
token is issued with `--authority-db`; exactly the capabilities its grants name, for one tenant, until it expires,
revocable). **And** a person approves the individual request. An approval creates no authority and cannot replace it.
The authority is checked when the agent proposes, when a person decides, and again just before the change: revoking an
agent (`agent_tokens revoke --authority-db`, or ending its connection) leaves its waiting requests impossible to
approve; a person can still reject them. Developer-mode preauthorization stands in for the approval only, never for the
authority. A deployment with `AGENTIC_OS_WRITES_DIR` and no authority store refuses every proposal, in every profile.

**Permitted, approval required, or denied.** Every lookup and proposal gets one of three answers, and **an approval only
ever satisfies "approval required"; it never overrides a denial**:

| Answer | When |
|---|---|
| permitted | a lookup, or following your own request |
| approval required | a change: it is proposed and waits for a person |
| denied | refused with `not_authorized (<code>): <what to do>`; nothing is created |

Checked in order: the named grant (by the gateway); `tenant_not_granted` (the tenant lacks `app:<name>` or has expired);
`permission_denied` (the deployment's permissions plane); `no_approver` (nobody configured could approve, so no request is
left waiting for nobody); `no_authority` (a change whose requesting agent has no current stored authority for it). A financial lookup without `egress:financial` returns `missing_grant` and reads nothing: there is
no export approval to wait for. The checks run when a change is proposed, again when a person approves it (a denial then
leaves the request waiting; rejecting is always possible), and again just before it is performed.

**With permissions switched on**, this plane is gated like an app, as `governed-writes` (tools classified in
`agentic_os/tool_actions.py`); Projects installs its gate and does not start if it cannot. Basic permissions:
`agentic-os permissions init` grants the lookups, `--include-write` the proposals, and each can be revoked by itself. Note
that basic permissions authorise the app INSTANCE, not callers: an instance with write grants lets every caller who can reach it write
(here: every agent holding the gateway grant may propose; a person still approves). Enterprise permissions
are asked about the agent's own identity (user `agent:<id>`, role `external-agent`, its tenant), and the approving person
must also be allowed the tool, as the identity your enterprise layer verifies for their request; if it cannot identify a
browser session, the approval is refused.

## Approving: the pages in Projects

Wherever something can await a person (governed writes, or a registered Edge Sentinel or redevops-qa), Projects serves:

```
/approvals                           everything waiting, and what was recently settled
/approvals/writes/{request_id}       one governed write
/approvals/{product_id}/{record_id}  one Edge Sentinel action or quality run
```

A proposal's answer carries `approval_url`, the link to its card; an agent hands it to a person. It names a record and
carries **no credential**. Set `PROJECTS_PUBLIC_URL` (or the OAuth issuer) to make it absolute; otherwise it is the path.
A card shows the requesting agent, the tenant, the application, exactly what would change, the affected records, when the
approval expires and afterwards what happened. It offers the application's own interface where there is one (set
`ERPNEXT_PUBLIC_URL`, `CHATWOOT_PUBLIC_URL`, `TWENTY_PUBLIC_URL` to the addresses people use). ERPNext, Chatwoot and
Twenty have no approval step for these proposals, so they are decided here; a draft purchase order is then submitted in
ERPNext.

**Sign in** with the credential you have: the operator's user and password, the admin token, or a tenant's approver (or
requester) token. The session is a cookie (HttpOnly, SameSite=Lax) naming a server-side record that lives 8 hours at most
and 30 idle minutes; removing or replacing the credential ends it at once, as does a restart. A decision also needs the
session's CSRF token and the same origin. Sign-in is refused over plain HTTP except from this machine (an SSH tunnel to
localhost). **A configured credential always signs in**, whatever has failed before it: limits only slow or refuse wrong
answers. An address with eight failures in five minutes has its next attempts delayed and its wrong ones answered 429;
during a flood from many addresses every failure is slowed. These limits are not what protects a credential: behind a
proxy the caller may choose the address the server sees, and the other gated routes accept the same operator password
without an attempt limit. Use long random credentials. Behind `PROJECTS_OPERATOR_GATE`, a session opens these pages and
nothing else.

The pages apply what the APIs apply: a tenant approver needs `writes:decide` for a governed write and `projects:write`
plus the product's `products:<id>` for a product action; a requester never decides a write, and decides nothing once its
tenant has an approver. The same decisions are available to API clients:

```
GET  /api/writes?state=pending
GET  /api/writes/{request_id}
POST /api/writes/{request_id}/decision    {"approved": true, "digest": "<the digest shown>"}
```

**How it holds.** Each proposal is a one-node mission bound to the capability and the inputs, parked at the Mission
Runtime's approval gate. The runtime records who approved and a digest of what they were shown. The write runs once, then
the application is read back. States: `pending`, `executed_verified`, `executed_unverified` (written, but the read-back
did not confirm it), `no_change` (it already held), `previewed` (shadow mode), `rejected`, `expired`, `failed` (nothing
was changed) and `outcome_unknown` (the application may have made the change; it is **not** sent again, so look before
asking again). The ledger holds only a digest of the inputs. The request database keeps the inputs for
`AGENTIC_OS_WRITES_RETENTION_S` (7 days; 0 erases them at once) after a request finishes, so a person can still see what
was approved, then erases them. One Projects process should own the state directory.

### Long actions run as jobs

A model rendering a video takes minutes. Approving it does not hold the request open: the decision returns as soon as the
work ends or after about two seconds, whichever is first, with `state: deciding` and
`job: {job_id, state: running, started_at, heartbeat_at}`. The job id **is** the request id: read the result with
`GET /api/writes/{id}`, `media.request_status`, or the approval's page, which reloads itself while the job runs. The same
holds for a run covered by developer mode. The job is the request's own durable record: it cannot be approved or started
a second time, and if the service stops while it runs, the heartbeat stops and it ends `outcome_unknown`, to be checked
in the application, never run again.

## Developer mode: scoped preauthorization

For building and testing against a deployment, a person can preauthorize **one agent** to have a few low-consequence
changes performed without a separate approval for each. It is off unless `AGENTIC_OS_DEVELOPER_MODE=1` **and** the tenant
has `writes:preauthorize` and `writes:decide` among its `policy_refs`.

```bash
curl -sS -X POST "$PROJECTS/api/writes/preauthorizations" -H "Authorization: Bearer $APPROVER_TOKEN" \
  -H 'Content-Type: application/json' -d '{"agent": "agent:dev1", "actions": ["erp.request_comment"],
  "match": {"doctype": ["Sales Invoice"]}, "max_uses": 5, "minutes": 60, "reason": "building the follow-up flow"}'
```

`GET /api/writes/preauthorizations` lists them with every use; `POST .../{id}/revoke` ends one at once.

- **Only a person who may decide** that tenant's changes creates or revokes one. Agents and requester credentials cannot.
- At most 50 uses within 8 hours, for named actions, optionally limited to exact input values.
- **Can be covered:** `erp.request_comment`, `erp.request_draft_purchase_order` (a draft), `support.request_private_note`
  (never sent to the customer), `crm.request_company`, `crm.request_person`, `social.request_post` **only as a draft**,
  `market.request_watch`.
- **Never covered:** payment corrections (and anything needing an attestation), paid or hosted model runs, scheduled posts,
  change plans, application installs, and any action added later until it is listed deliberately. A stored record cannot
  widen this.
- It changes **who approved**, not what is checked: the same decision path, tenant grants, enterprise permissions gate,
  execution and read-back. If anything denies it, the request waits for a person and the use is given back. The decision
  records `preauthorization:<id> (granted by <person>)`.
- Revoking an approver's credential does not by itself end what they preauthorized: revoke it, or let it expire (8 hours at
  most). Turning the deployment switch or the tenant's `writes:preauthorize` off stops all of them at once.

## Tenants

A deployment that declares tenants (`AGENTIC_OS_TENANT_LIMITS`) limits **every** read to what the token's `--tenant` is
granted there, the same list that scopes that tenant's own sign-in:

| The tenant's `policy_refs` | What its agent reads |
|---|---|
| `project:*` | all projects, with their status, missions, pending approvals and sources |
| `project:<id>` | those projects in the project list, and their listing only. Missions, approvals and sources are not reliably separable by project, so a tenant that may not see every project gets none of them |
| `dashboards:<source>` or `dashboards:*` | figures counted from those sources, within the tenant's projects (needs the `dashboards.read` grant) |
| `egress:financial`, `egress:financial:<source>`, `demo:financial` | the money in those sources, for agents that hold a financial grant too (docs/DASHBOARDS.md) |

A tenant with no entry, an expired one, or limits that cannot be read, sees nothing. This includes the shared bearer,
whose tenant is `demo`. Without `AGENTIC_OS_TENANT_LIMITS` the deployment has one owner and reads are not scoped, except
dashboards, which always need the agent's tenant to be granted their sources.

**Changed behaviour:** before this release the gateway showed every holder the deployment's default project, whatever its
tenant. On a deployment with tenant limits, add an entry for each agent tenant.

## Customers' agents (delegation)

A tenant's customer can let an agent act for them, within limits the tenant sets. The contracts are
`runtime_contracts.delegation` (external-principal, delegation-ceiling, delegation-grant, delegation-revocation v1). The
gateway carries a copy (`agent_gateway/delegation_contract`) until runtime-contracts is released with them, and checks it
against the same golden vectors.

- **Ceiling.** A person of the tenant with an administrative role sets it and revokes it. It lists the customer-facing
  capabilities an agent may be given (`retail.claim.submit`, `retail.claim.add_evidence`, `retail.claim.status`,
  `retail.order.read_own`), the longest lifetime, the call limit and the consent methods. Money movement is always
  forbidden: any capability name with a money word in it (refund, payout, transfer, charge, payment, billing, credit,
  capture and similar, in any case) is refused in a ceiling and in a grant. A revoked ceiling's id is not reused.
- **Grant.** It records one customer's consent for one agent client, within the ceiling. It binds `customer_ref`
  (= the customer) and the orders, and is minted by the service, never by an agent. A support-verified consent names a
  witness who must hold a role at the tenant. A grant can only be narrowed: the narrower grant is a subset in every
  respect, keeps the same consent, and gets at most the calls its parent has left. The parent must be live in the same
  transaction that records the narrower grant, and it ends there. The customer, the agent itself or a person of the
  tenant with a role can revoke a grant. Revoking it also revokes every grant narrowed from it.
- **Principal.** The agent presents a `cdg_` token, which is stored only as a SHA-256 digest and looked up by it. Its
  principal is `agent:dlg:<grant_id>` (`actor_kind=customer_agent`, `delegation_id`, `acting_for`). The authority is the
  grant compiled into an attenuated child of the ceiling's envelope, so revocation, expiry and ceiling changes take
  effect on the next call.
- **On every call** the gateway applies these rules:
  - only the grant's capabilities are visible;
  - MISSION capabilities are refused;
  - every side-effecting call needs an idempotency key, in every profile, in the delegation's own key space;
  - no standing grant replaces an approval;
  - the arguments are checked against the live grant. `customer_ref` is one value; an argument whose name differs from
    a bound one only in case or punctuation is refused. Under an amount cap, `retail.claim.submit` must state
    `amount_minor` (0 for none), and no other argument may name an amount.
- **Approvals.** No agent approves, and neither do the customer or the person who witnessed the consent. Ids are
  compared case-insensitively, without surrounding whitespace. The gateway's approval inbox and governed writes apply
  the same rule. A customer's agent is never preauthorized.
- **People.** The service checks people against a role registry: the one the deployment passes (for the Projects API,
  `AGENT_GATEWAY_DELEGATION_ROLES_FILE`, a JSON file `{"<tenant>": {"<person id>": "<role>"}}`), else the
  `directory_identity` extension point. Without a registry, setting a ceiling, a support-verified mint and a revocation
  by a person of the tenant are refused with `missing_capability`. The customer's own operations need no registry.

  The Projects API refuses to start if the roles file is unsafe. On every system it refuses a file that:
  - is not a regular file;
  - names a tenant or a person twice;
  - does not have the shape `{"<tenant>": {"<person id>": "<role>"}}`.

  On Linux and macOS (POSIX owners and modes) it also refuses a file that:
  - its group or other users may write;
  - is owned, or has any directory above it owned, by a user other than the process's own or root;
  - has a directory above it that its group or other users may write, unless that directory is sticky (like `/tmp`).

  The path is resolved first, so a symbolic link is followed, not refused, and the file it points to is the one checked.
  That file is then opened, every check is made on the open descriptor, and the descriptor is what is read. A file renamed
  over the path after the check is never the one read. On POSIX the resolved path is opened with `O_NOFOLLOW`, so a link
  swapped in after the resolve is refused. There is no size limit on the file.

  Windows has no POSIX owners or modes, so the gateway reads the access control lists instead: the owner and DACL of the
  open file, and of every folder above it up to the drive root. It refuses to start when:
  - the file, or any folder above it, is owned by someone other than the service's own account, SYSTEM, the
    Administrators group or TrustedInstaller;
  - anyone else may change the file: write or append data, write its attributes or extended attributes, delete it, or
    change its DACL or owner (generic write and generic all count);
  - anyone else may delete, rename or replace what a folder above it holds: delete the folder, delete a child (rename
    counts), or change the folder's DACL or owner. Only being allowed to create new files or folders in it is accepted,
    like a sticky POSIX directory: that cannot replace an entry that already exists. Windows grants this on the drive
    root to Authenticated Users, and on `C:\ProgramData` to Users, by default;
  - a descriptor cannot be read or parsed, or has no DACL, an empty DACL or a NULL one. The check fails closed.

  Read access for others is not counted, as on POSIX (a `0644` roles file is accepted). Deny entries are ignored, and a
  group is not expanded into its members. Both can only make a refusal more likely, never an acceptance: an allow entry
  that a deny entry cancels is still refused, and so is an allow entry for any group other than those named above, even
  if every member is trusted.

  Protect the folder that holds the roles file, and check the folders above it. For example, for a folder only
  administrators may change and the service account may read (from an elevated prompt):

  ```
  icacls C:\ProgramData\RolesConfig /inheritance:r /grant:r *S-1-5-18:(OI)(CI)F *S-1-5-32-544:(OI)(CI)F "<service account>:(OI)(CI)RX"
  icacls C:\ProgramData\RolesConfig /setowner *S-1-5-32-544 /T
  ```

  The second line matters: a folder or file created by an operator who is not elevated is owned by that operator's own
  account, which is not trusted, so the gateway refuses it until the owner is the Administrators group (`/T` sets it on
  the roles file inside too).

  Windows has no `O_NOFOLLOW`. Directory junctions (`mklink /J`) need no privilege, and symbolic links need none when
  Developer Mode is on. So a link or junction placed in a folder above the roles file between the resolve and the open
  is stopped only by that folder's ACL, which the check above verifies. The folders checked are those of the resolved
  path, so a link does not hide the real ones. Windows refuses to rename over the file only while it is open (during
  the read at start-up); at rest the DACL check is what protects it. Use an absolute path.

  A path on a share (`\\server\share\...`) is judged only up to the share root: the share's own permissions and the
  folders above the share on the server are not seen. A share root whose descriptor cannot be read refuses the file.

  Under WSL the gateway is a Linux program. A roles file on a Windows drive (`/mnt/c/...`) reports mode `0777` there and
  is refused. Keep it on the Linux file system.

  Only the roles listed in `AGENT_GATEWAY_DELEGATION_ADMIN_ROLES` (comma-separated) may set or revoke a ceiling. If the
  variable is unset or empty, nobody may.
- **Applications** read who is acting from `agent_gateway/delegation_ports.py` and never build these values themselves:
  - `principal(request)`: the verified principal and its kind. A customer's agent's client id is the grant's;
  - `grants.read(id)`: the live grant, read again on every call;
  - `clock`;
  - `person(request)` with a role from the deployment's registry (a blank role is no role).

  Everything a customer's agent submits is evidence class `agent_claim`: the customer's assertion. A grant binds the
  customer and the orders, not a claim: the application checks that a claim belongs to that order and customer.
  Handlers receive the gateway's governed envelope, as for any other caller.
- **Logs.** When a handler fails on a customer's agent's call, the server log records the exception type and where it
  was raised, never its message.
- **One business action, sent once.** A capability can declare `business_key`, the argument names that identify the
  business action (for a claim: `order_id`, `claim_type`, `line_ids`, where a list counts as a set). The gateway then
  reserves the action under the tenant in the durable authority ledger (`agent_gateway/business_keys.py`). Values are
  compared after NFKC normalisation and case folding; an integer equals its decimal text, and a single value equals a
  list holding only that value. A value is an identifier, checked against an allow-list after normalisation: letters,
  digits and other numbers, the characters `- _ . / : # @ + & '`, and single spaces inside it.
  - A character that shows nothing or changes the one before it is refused with `business_key_invisible_character`:
    control and format characters (zero-width characters, direction marks, a soft hyphen, a byte-order mark), combining
    marks and variation selectors left after normalisation, line and paragraph separators, the Hangul fillers (U+115F,
    U+1160, U+3164, U+FFA0) and the braille blank (U+2800).
  - Any other character outside the allow-list (symbols, private-use and unassigned code points) is refused with
    `business_key_character_not_allowed`. Two spaces in a row are refused with `business_key_invalid`.
  - An accent typed as a separate mark is combined first, so both spellings of `café` are one id. A no-break space
    counts as a space. Scripts whose ids still hold combining marks after normalisation are refused, and the caller is
    told why.

  Case folding can make two different ids one action (`straße` and `STRASSE`). That is the safe direction: a false
  duplicate that a person resolves, never a second send.

  The same values sent again, from any agent, channel, mission or idempotency key, are refused `duplicate_action`,
  including after a restart. Once the handler has answered, the action is marked answered and stays open until a person
  of the tenant, or the owning workflow's verified decision seal, resolves it. A seal is checked against the lease id
  (`open_lease`), so a seal for one submission cannot end a later one.
  - `denied`, `withdrawn` or `needs_more_evidence` returns it, so it may be submitted again.
  - `paid` settles it for good.
  - A handler that refuses before applying anything returns `HandlerResult(ok=False, not_applied=True)`. The action is
    returned, so the customer can correct it and submit again.
  - Until the handler answers, the outcome is unknown. This covers a handler that is still running and a process that
    died inside the handler. It also covers a handler that failed after the send. The action is refused the same way,
    and `resolve` refuses it with `outcome_unknown`.
  - Only a person of the tenant moves an unknown action on, with `reconcile_unknown` and named evidence (a provider
    reference or a read-back). The deployment's evidence verifier checks the evidence against the lease id it is given.
    `not_applied` returns the action. `applied` makes it open, waiting for a decision.
  - Nothing is reconciled while the handler may still be running. A dispatched action that has no answer is refused
    with `handler_may_be_running` until the handler deadline has passed since its `dispatched_at`. The gateway writes
    `dispatched_at` in the same ledger transaction as the dispatch. The Projects API reads the deadline from
    `AGENT_GATEWAY_BUSINESS_HANDLER_DEADLINE_S` (seconds, at least 60; default 3600). Set it at or above the longest a
    business-keyed handler can run, provider timeouts and retries included. An action whose handler failed (unknown)
    has stopped running, so it can be reconciled at once.
  - The handler's own writes (answered, failed, nothing applied) and the verdict are each a compare-and-set on "no
    verdict and no answer yet". The first one wins. A handler that answers after a verdict changes nothing: a late
    "nothing applied" never overrides `applied`, and a late success never reopens a returned action.
  - The verdict is written once. A `not_applied` verdict returns the action in the same ledger transaction, so a crash
    cannot leave a verdict without its release. A row an earlier kernel left half done (`not_applied` recorded, action
    not returned) is completed by the next `reconcile_unknown`. A concurrent second reconciliation, or one that races
    the handler's answer, is refused with `reconcile_conflict`, and `applied` is never downgraded.
  - An evidence reference is bound by its canonical form (surrounding space dropped, NFKC, case folded, invisible
    characters and spaces dropped), and the raw text is kept in the record. It is bound only after the verifier has
    answered `applied` or `not_applied` for that action. Naming a bound reference for another action is refused with
    `evidence_reused`. A person who names another action's evidence gets `evidence_inconclusive` from a conforming
    verifier, and nothing is bound, so evidence cannot be used up for another action.

  **A conforming evidence verifier.** The kernel installs none; the workflow that installs one must pass the suite in
  `tests/conformance/_evidence_verifier_suite.py`. The suite is run against a reference verifier and against a
  deliberately broken variant for each rule. A conforming verifier:
  - answers only for evidence about exactly the tenant, capability, business digest and lease id it is given, and is
    inconclusive for anything else, including an earlier or later submission of the same action;
  - is inconclusive for evidence observed before the lease was dispatched;
  - never answers for a reference it has already answered for another lease, even if the provider's record later
    names that lease;
  - answers `not_applied` only from a read-back observed after the handler could no longer act (after its answer or
    failure was recorded, or after `dispatched_at` plus the handler deadline), never while the handler may run;
  - treats a reference the provider does not know as inconclusive, never as `not_applied`.

  The Projects API verifies people against the same role registry as delegation. The owning workflow installs its seal
  and evidence verifiers once, through `app.state.agent_gateway_business_keys.configure(...)`. A verifier that is set is
  never replaced. Without a verifier, nothing that verifier would check is accepted, and the action stays open. Partial
  overlap between different keys is the workflow's to check.

This covers delegation within **one retailer**: a grant store holds the tenant of its first ceiling. Checking and
writing that tenant is one `BEGIN IMMEDIATE` transaction, so two threads or two processes on the same file cannot add a
second one. A store is never re-homed: revoked ceilings still name their tenant.

There are three extension points (`agent_gateway/delegation_extensions.py`): `cross_tenant_isolation`,
`multi_retailer_admin` and `directory_identity`. An edition provides each as an object implementing that point's
method: `isolates(tenant, other)`, `may_administer(tenant, person)` and `role_of(person, tenant)`. It registers them at
deployment time, once. Registration closes when the first delegation service starts, and nothing can be registered,
replaced or removed after that. The kernel calls the provider every time and acts only on an answer of exactly `True`.
The kernel never imports a provider.

A second tenant is checked when a ceiling is set, when a grant is minted, when the store is opened, and on every call.
Where an extension point is needed and not registered, the request is refused with `missing_capability` and nothing is
changed. Where a provider says no, it is refused with `extension_refused`. These guards protect against code paths, not
against other code running in the same process.

To enable it, set `AGENT_GATEWAY_DELEGATIONS_DB` (the grant store) together with `AGENTIC_OS_AUTHORITY_DB` (durable
authority). The service uses the gateway's own authority store and ledger. Without both, a `cdg_` token is not accepted.
Behind the sign-in gate a live grant's token passes for `/api/agent-gateway/` only. This release has no endpoint that
issues tokens to customers.

## Dashboards

`dashboards.list` and `dashboards.get` return the figures the app shows, built with the access of the agent's tenant. A
table is cut to 10 rows and says how many there are; the records behind a number (the drill-down) are not exposed. E-mail
addresses are masked. **Names of people and companies in table rows are not masked**: grant `dashboards.read` only to an
agent that may see them. The shared bearer never has this grant. **Money needs the financial-data grant as well** (the
agent's and its tenant's): without it ERPNext, economic, billing and Metabase dashboards answer
`not_authorized (missing_grant)` and are listed under `needs_financial_grant`; CRM and AI-usage figures keep their counts
and show amounts as withheld.

## Endpoints

| Path | What it is |
|---|---|
| `GET /api/agent-gateway/capabilities`, `POST /api/agent-gateway/capabilities/{name}/invoke` | REST. The JSON body **is** the arguments (`{"dashboard_id": "finance"}`), not wrapped in `arguments` |
| `POST /api/agent-gateway/mcp` | MCP-**shaped** (`{"method","params"}`). Not the MCP protocol: standard MCP clients cannot use it |
| `/api/agent-gateway/mcp-server/` | MCP Streamable HTTP, for standard MCP clients (`Authorization: Bearer <token>`) |

## Behind the sign-in gate

With `PROJECTS_OPERATOR_GATE=1` an agent's **own** token passes the gate for paths under `/api/agent-gateway/` and
nothing else; the gateway then authenticates and authorizes it again. The shared `AGENT_GATEWAY_TOKEN` does not pass the
gate: it names no one.

## Not in the shipped image yet

The published Projects image does not install the `mcp` extra, so `AGENT_GATEWAY_MCP=1` needs an image or environment
that does. REST, per-agent tokens and OAuth need nothing extra. Governed writes, approval cards for an external agent's request,
a page for managing connections, and a launcher-issued local token are not built.
