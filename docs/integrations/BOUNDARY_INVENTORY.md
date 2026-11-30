# The boundary inventory (integration phase I-5)

Everything on this page is **fixture-tested**: the clients are driven over injected transports, fakes and `httpx.MockTransport`; no provider was contacted and no network call was made. Nothing here is `real-service-tested`, `provider-sandbox-tested` or `production-verified`. The machine-readable record is [`integration_status.yaml`](../../agentic_os/integrations/business/integration_status.yaml). Foundations: [FOUNDATION.md](FOUNDATION.md), [AUTHORIZATION.md](AUTHORIZATION.md), [W1.md](W1.md).

Community edition: one host, one tenant boundary per call.

## What it is for

W1 built `OutboundBoundary` and put four capabilities behind it. The product also holds older code that can reach a provider on its own: senders, publishers, CRM write clients, the governed-write operators, and each app's own clients. This phase answers three questions with files that are generated or tested, not kept by hand: what can cause an external effect, how is each path enforced, and what stops a new one from going around the boundary.

## 1. The inventory

`agentic_os/integration/boundary_inventory.yaml` is **generated**: `python -m agentic_os.integration.boundary_scan --write`. It is the merge of two things.

* A scan (`agentic_os/integration/boundary_scan.py`): an AST walk of `agentic_os/`, `integrations/` and `apps/` (tests excluded) that finds, per top-level symbol, the call sites that can reach outside the process: HTTP clients and a module's own HTTP helper called with a write verb, SMTP and IMAP, sockets, subprocesses, the provider-seam methods (`send`, `publish`, `post_message`, `refund`, ... even when the transport is injected), `*_from_env` client factories, and every side-effecting gateway capability. A call whose line carries `# boundary: read (why)` is a request that changes nothing at the provider (a search, an OAuth token request, a generation request). A route decorator (`@app.post`) declares an endpoint of this server and is not a call.
* The decisions (`agentic_os/integration/boundary_decisions.yaml`, hand-written and reviewed): per module or directory, the provider, the effect (`read`, `write`, `send`, `charge`, `publish`, `exec`), the enforcement class, the test that shows it, whether the owner has to decide, and the plan.

A symbol with no write, send, publish or charge site needs no decision (it is derived `READ-ONLY`, or `LOCAL` for a local process). Anything else with no decision makes `tests/test_boundary_inventory.py` fail, as does any difference between the committed file and a fresh build.

| Class | Meaning |
|---|---|
| `GUARDED` | the effect is made only behind `OutboundBoundary`, or the client refuses to act without a dispatch ticket in the production profile (section 2) |
| `EQUIVALENT` | not behind the boundary, but a test shows the same properties: approval bound to the content, idempotency, audit, the tenant kill switch, and no provider call without it |
| `LEGACY-PROPOSE-ONLY` | proposes only; a test shows it cannot reach a provider |
| `DIRECT-CLIENT` | a provider client that can act without the boundary; allowed only with an owner decision and a plan |
| `READ-ONLY` | reads, or sends a request that changes nothing at the provider (an inference call, a query posted as JSON); the note says which |
| `LOCAL` | a local process, or a call to a service of this deployment (a peer operator, the control plane, the user's own secret store) |
| `TEST-ONLY` | reachable only from tests, simulators and demonstrations |

### Counts

336 symbols; 172 of them have a write, send, publish or charge site or are side-effecting capabilities. "Before" is the same rows classified as the tree stood at the start of this phase: only the W1 adapters and the four W1 capabilities were behind the boundary; nothing else carried a guard.

| Class | all rows before | all rows after | write-like before | write-like after |
|---|---|---|---|---|
| GUARDED | 8 | 47 | 8 | 45 |
| EQUIVALENT | 0 | 4 | 0 | 1 |
| LEGACY-PROPOSE-ONLY | 6 | 6 | 6 | 6 |
| DIRECT-CLIENT | 96 | 53 | 91 | 53 |
| READ-ONLY | 144 | 144 | 24 | 24 |
| LOCAL | 62 | 62 | 23 | 23 |
| TEST-ONLY | 20 | 20 | 20 | 20 |

The 53 direct clients are 43 in the apps (separate deployables with their own gate) and 10 elsewhere that wait for an owner decision (section 4).

## 2. The guard that closes the bypass

`agentic_os/dispatch_guard.py` is the one shared mechanism; it is not an authorization system of its own. A client method that sends, posts, writes a record or refunds carries `@provider_effect(operation, provider)` (or calls `require_dispatch(...)` where the verb is chosen at run time). The call is refused unless one of these holds, and every exception is recorded in the guard's audit (`direct_audit()`, and a JSON-lines file when `AGENTIC_OS_DIRECT_PROVIDER_AUDIT` names one):

1. **A boundary dispatch is active.** `GovernedAdapter.deliver` verified a ticket the boundary's own mint issued for this effect and entered `boundary_dispatch` for the duration of the provider call. The ticket's operation (and provider, when the client names one) must be the client's own: a ticket for a CRM write does not let a message client send.
2. **An equivalent enforcement is active.** `GovernedWrites` enters `equivalent_enforcement` only after it checked the Mission Runtime's approval marker, authorization again, and the tenant kill switch, for the request it is performing. This is the path section 3 shows to be equivalent.
3. **An explicit opt-in, outside production.** `AGENTIC_OS_ALLOW_DIRECT_PROVIDER=<why>` or `direct_provider_opt_in("why")`; the use is recorded and logged once per operation. The test suite sets it by name in `tests/conftest.py`; the tests that prove the refusal clear it.

In the **production** profile only 1 and 2 hold: an opt-in is refused. A packaged build with no profile set, or an invalid one, is treated as production. Which code may enter 1 and 2 is pinned by an AST test (`boundary_dispatch` only in `integration/outbound.py`, `equivalent_enforcement` only in `governed_writes/service.py`); `direct_provider_opt_in` appears in no shipped module.

`tests/test_boundary_migration.py` finds every guarded function by scanning the code, calls each directly in the production profile with an opt-in set, and requires the refusal `no_dispatch_ticket` and an audit row; it names the senders, publishers and CRM writers the owner listed. A static test (`tests/test_boundary_inventory.py`) fails when a symbol claimed `GUARDED` or `EQUIVALENT` has a write site outside a guarded function (a shared transport helper is named as such, and every call into it with a write verb is a site of its caller), and when a new client with an unguarded write and no decision is added.

### Behaviour change to know about

In production a direct call to a guarded client is refused. That includes the `twenty_operator` mission operator over `TwentyWriteClient`, `world/outreach.send_outreach` with any connector, and the legacy publishers. They keep working in development under the opt-in. To make one work in production, dispatch it through the boundary (section 3).

## 3. What moved behind the boundary, what is shown equivalent

**Behind `OutboundBoundary`** (adapters in `agentic_os/integration/legacy_adapters.py`, each a `GovernedAdapter`; tests in `tests/test_boundary_migration.py`):

| Effect | Client | Boundary capability | Operation | Authority |
|---|---|---|---|---|
| email | `world.connectors` senders (Postmark, Gmail SMTP, HubSpot or Apollo sequence), `send_email` over a delivery provider | `comms.send` | `email.message.send` | per-action approval or a standing policy; consent, provider policy, quota |
| chat | `collaboration` providers (Slack, Teams, Google Chat, WhatsApp) | `comms.send` | `chat.message.send` | the same |
| social post | `PostizClient`, `MetaGraphPublisher` | `social.post.publish` | `content.publish` | one person's approval of exactly this text, media digest, channel and time; no grant can stand in |
| CRM | `TwentyWriteClient` (person, company) | `crm.person.upsert`, `crm.company.upsert` | the same | approval or a terms grant; shadow mode writes nothing and is reported as not sent |
| billing | a Lago credit note | `billing.refund.execute` | the same | one person's approval of the invoice, the amount in minor units and the currency; no grant; never above the invoice's refundable total, never another currency |

A sender that reports a bare failure (the Gmail SMTP connector, `MetaGraphPublisher`) is treated as an **unknown outcome**: the outbox does not resend it and a reconcile is the next step. Providers added to the policy table for this phase (`postmark`, `smtp`, `slack`, `msteams`, `google_chat`, `postiz`, `meta`, `lago`) carry conservative local quotas; their own limits and terms were not read, and each entry says so.

**Shown equivalent** (`tests/test_boundary_equivalence.py`): `GovernedWrites` (app records in ERPNext, Chatwoot and Twenty, Postiz posts, VibeXGen generation, Market Radar watches and plans). For each of the five actions covered by the writes fakes: a proposal reaches nobody; the approval is bound to the inputs digest (a wrong digest is refused), is single-use and is recorded with who and what; one idempotency key is one request; the tenant kill switch is read at the last moment; and the same provider clients called any other way in the production profile are refused. The Postiz post is still a governed write; moving it to `social.post.publish` is an owner decision (below).

**Propose-only** (`tests/test_boundary_propose_only.py`): `app_record_`, `media_`, `market_` and `economics_capabilities` import no HTTP, mail, socket or subprocess client and call none of the writers' write methods; each changing capability, called through the mounted gateway in the production profile, opens a request and leaves the provider untouched until a person approves; an agent without the grant cannot open one.

## 4. What is left, and the decision it needs

| Where | What | Why it is left | Decision |
|---|---|---|---|
| `apps/*` (43 rows) | each app's own client for Lago, ERPNext, Chatwoot, Listmonk, Twenty, Postiz, Metabase, Zitadel, mail, CrowdSec, NetBird | separate deployables with their own gate (an operator credential or a resumed Mission node). That marker is not bound to the content, the call is not idempotent at the provider, the kill switch does not reach it and nothing is receipted in the boundary's audit | route each approved write through an operation (`billing.refund.execute` exists; Listmonk, ERPNext, Chatwoot and Postiz writes need adapters) or retire the direct client; each app needs a boundary reachable from its process |
| `channels.py`, `revenue/gateway.py`, `mission/reconcile_jobs.py` | notices to the deployment's owner (Telegram, Slack, Discord, SMS) | the recipient is configuration, not an agent's choice; no consent applies; the kill switch does not reach them today | leave outside, or add an `owner.notice` operation under a standing policy |
| `interaction/channels_telegram.py`, `channels_whatsapp.py` | replies in a conversation a person opened with the product's own bot or number | `send_text(conversation_id, text)` can address any chat id it is given; the window and template rules are applied only on `comms.send` | decide whether a reply to the principal needs the boundary (a class `assistant_reply` under a standing policy) |
| `support_autonomy_app.py` | customer-facing support replies through a connector adapter in another repository | that adapter checks an authority envelope, which is not a per-action approval of this content | route `ConnectorMessagingPort.send` through `comms.send` |
| `integrations/google_app.py`, `microsoft_app.py` | writes to the user's own Docs, Sheets and Graph files | run under the app kit's authority envelope; not a message or a record in a customer provider | decide whether a document write needs a `doc.write` operation |
| `visualization/client.py` | dashboards and cards in the deployment's own Metabase | no customer data leaves | decide whether it needs an operation |
| `content/clients.py` publishers (vibexgen.io, X, LinkedIn) | kept and guarded, no boundary adapter | which networks the product publishes to is the owner's | add adapters for the networks that stay |
| `world/connectors.py` HubSpot and Salesforce record writes | guarded, no boundary adapter | the HubSpot policy lists the operations; no adapter wraps them yet | add them when a W1-style workflow needs them |
| `governed_writes/media.py` Postiz post | an equivalent governed write | one approval bound to the media digest and channel is `social.post.publish` | move it |
| `agent_gateway/economics_capabilities.py` | a payment correction is a proposal | one that moves money has to be `billing.refund.execute` | when corrections are executed |
| `integrations/voice-pipecat` | request capabilities that hand a proposal to the integrator's port | the port is the integrator's | route voice outreach through `comms.send` |

Nothing was deleted: the older clients and contracts are gated, not removed.

## 5. Keeping it true

* `tests/test_boundary_inventory.py` (permanent): the committed inventory equals a fresh build; no undecided path; every evidence reference is a test that exists; a `DIRECT-CLIENT` row has an owner decision and a plan; a `GUARDED` or `EQUIVALENT` row has no unguarded write site; only the boundary and GovernedWrites can put a client in authority; no shipped module uses the opt-in.
* `tests/test_outbound_bypass.py` (permanent): the classification of gateway capabilities now reads the generated inventory.
* To add a client that writes: decorate its write methods with `@provider_effect`, add an adapter to `legacy_adapters.py` (or decide it `DIRECT-CLIENT` with an owner decision), add the provider to the policy table if it has none, run `python -m agentic_os.integration.boundary_scan --write` and read the diff.

## 6. What is not done, and not claimed

* Nothing ran against a real provider; every adapter is exercised over injected transports. The Lago refund shapes (invoice read, credit note with an idempotency header) follow the calls the billing app already makes; they were not run against a Lago.
* The apps' write paths are inventoried, not migrated (section 4).
* A refund's reconcile has no lookup: an unknown outcome stays unknown until a person looks, and nothing resends it.
* The guard is process-local: it protects code in this repository's processes; a script outside them that holds a provider credential can still call the provider.

## 7. Phase I-6 additions (W4, calendars)

`calendar_adapters.py` (Google Calendar and Microsoft Graph, `GovernedAdapter` subclasses: a write demands a ticket, a read demands one too) is `GUARDED`; `calendar_sim.py` is `TEST-ONLY`; the three calendar write capabilities are `GUARDED` rows of `outbound_capabilities.py` and the two reads are registered there as non-side-effecting capabilities (they are not in `OUTBOUND_CAPABILITIES`). Regenerated counts: 341 rows; GUARDED 50, READ-ONLY 145, TEST-ONLY 21, the rest as above. Details and the tests that show it: [W4.md](W4.md).
