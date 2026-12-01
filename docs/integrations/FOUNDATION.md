# Integration foundation (phase I-1)

Everything on this page is **fixture-tested**: providers are in-test fakes, signatures are produced by the tests with each provider's documented scheme, nothing is sent and no provider account was used. It has not been run against a provider sandbox or production; the webhook schemes for Chatwoot and Twenty, and the Twenty CRM adapter, were later run against real self-hosted services ([REAL_SERVICE_TIER.md](REAL_SERVICE_TIER.md)). The machine-readable record is [`agentic_os/integrations/business/integration_status.yaml`](../../agentic_os/integrations/business/integration_status.yaml) (classes: `fixture-tested`, `real-service-tested`, `provider-sandbox-tested`, `production-verified`; an item is promoted only by a recorded run of that class, never on mocks).

This is the Community edition: a single host, a single tenant boundary per call. Per-user permissions on records and channels, and resolving a webhook to a tenant (a WhatsApp `phone_number_id` to its tenant, say), are Enterprise and are not here.

## What it is for

Business integrations (messaging channels, CRM, billing) need the same four things whichever provider and however it is connected:

1. inbound events that are authentic, deduplicated and not lost;
2. a record of who agreed to be contacted, for what, on which channel, checked again at the moment of sending;
3. outbound effects that are not repeated when their outcome is unknown;
4. the provider's own limits (windows, templates, quotas, cost, what may be done with its data) applied before and after approval.

It extends existing parts rather than adding parallel ones: `EventInbox` (now with a durable subclass), the three suppression mechanisms (kept, now adapters into one store), the gateway idempotency store (now with a SQLite implementation), `connector_capabilities.yaml` (now with a provider policy table) and the pattern of the gate-notification outbox.

Shared records live in `runtime-contracts` (`runtime_contracts.integration`: `ConsentRecord`, `ConnectivityBinding`, `ProviderPolicy`, `StandingGrantTerms`; see its `docs/INTEGRATION_FOUNDATION.md`). **This code needs a `runtime-contracts` release that contains that module**; `pyproject.toml` pins v0.3.18 (with `discovery-runtime` v0.1.22, which requires the same `runtime-contracts` exactly). The webhook route, verifiers, durable inbox, tier mapping and idempotency store import without the module; the consent store, outbox, provider policy and bindings need it.

## Components

| Module | Purpose |
|---|---|
| `integration/webhook_verifiers.py` | Pure per-provider verifiers and event-identity extraction |
| `integration/durable_inbox.py` | `DurableEventInbox(EventInbox)`: SQLite inbox, claim/lease, DLQ |
| `integration/webhook_route.py` | `GET|POST /api/webhooks/{provider}`, opt-in, mounted in `mission/unified_server.py` like the gate-notify callback |
| `integration/consent_store.py` | Append-only consent and suppression store; `ConsentGate` for send paths |
| `integration/outbox.py` | `EffectOutbox` (states, reconcile) and `OutboundGuard` (the checks before approval and before the send) |
| `integration/provider_policy_table.py` | Loads the policy table into `ProviderPolicy`; `PolicyEnforcer`, `QuotaLedger` |
| `integration/bindings.py` | `BindingStore`, standing grants, `select_binding`, `resolve_credential` |
| `integration/tiers.py` | The one mapping between connector tiers 0..4 and gateway `RiskTier` 0..3 |
| `agent_gateway/sqlite_idempotency.py` | Durable idempotency store for the gateway |
| `integrations/business/connector_capabilities.yaml` | `provider_policies:` section (window, template class, quota, cost, data use) |

## Webhook ingress

Route: `POST /api/webhooks/{provider}` (and `GET` for the Meta subscription handshake). Enabled with `AGENTIC_OS_WEBHOOKS=1`; nothing is mounted otherwise. Public by signature, with no bearer token: it can only append an observation to the inbox. Configuration: `AGENTIC_OS_WEBHOOK_DB` (file), `AGENTIC_OS_WEBHOOK_SECRET_<PROVIDER>`, and for Meta `AGENTIC_OS_WEBHOOK_VERIFY_TOKEN_<PROVIDER>`.

| Provider (aliases) | Scheme | Replay bound | Dedup key |
|---|---|---|---|
| `meta` (`whatsapp`, `messenger`, `instagram`, `facebook`) | `X-Hub-Signature-256: sha256=<HMAC-SHA256(app secret, raw body)>`; `hub.challenge` handshake | dedup | digest of the body (a Meta delivery has no id of its own; a retry redelivers the same bytes) |
| `telegram` | `X-Telegram-Bot-Api-Secret-Token` equals the configured token | dedup | `update_id` |
| `stripe` | `Stripe-Signature: t=,v1=` over `<t>.<body>`, any `v1` of several | 5 minutes | event `id` |
| `generic` | HMAC-SHA256 over the body in `X-Webhook-Signature`, `X-Signature-256` or `X-Signature` | dedup | `X-Event-Id` or body `id`, else digest |
| `chatwoot` | `X-Chatwoot-Signature: sha256=` over `<X-Chatwoot-Timestamp>.<body>` | 5 minutes | `X-Chatwoot-Delivery` if present, else digest |
| `twenty` | `X-Twenty-Webhook-Signature` over `<timestamp ms>:<body>` | 5 minutes | `X-Twenty-Webhook-Nonce` if present, else digest |
| `frappe` (`erpnext`) | `X-Frappe-Webhook-Signature`: base64 HMAC-SHA256 of the body | dedup | digest |

Rules applied to every provider: the size limit is checked before any MAC work (256 KiB, 3 MiB for Meta); the signature is verified over the raw bytes before anything is parsed; comparisons are constant-time; a provider with no configured secret answers 503 and stores nothing; a refused delivery leaves no row; stored headers are an allow-list that never includes a signature or credential header. Answers: 200 only after the commit (accepted or an already-seen duplicate), 401 bad signature, 413 too large, 400 malformed identity, 404 unknown provider, 500 if the commit failed (so the provider retries).

The Chatwoot, Twenty and Frappe schemes were first written down in the unpushed local ref `feat/integration`, from the providers' public source. They were re-implemented here, not copied, and remain unverified against a live service.

## Durable inbox

Table `inbox_events` with `UNIQUE(provider, event_id)`. Accepting an event is one `BEGIN IMMEDIATE` transaction that inserts the raw bytes, their SHA-256, the allow-listed headers and the dedup key; the HTTP answer is sent after `COMMIT` returns (`synchronous=FULL`).

States: `pending` -> `processing` (lease) -> `done`, or back to `pending` with exponential backoff after a handler failure, or `dead` (the DLQ) once `max_attempts` (default 6) are used. A claim is an atomic update; completion and failure are fenced on the attempt token, so a worker whose lease expired and was taken over can neither complete nor fail the event (`LeaseLost`). A worker that crashes holding an event burns an attempt when its lease expires and the event is claimed again, so a poison event ends in the DLQ. `requeue(seq)` is the explicit replay of a dead event. Dedup keys are kept for `replay_window_s` (default 7 days, the longest provider retry horizon read) after receipt; `prune` never touches pending, processing or dead rows.

Guarantee: an event accepted before a crash is processed after restart; two workers (threads or processes) never hold one event at once; each event completes once. A handler can still run more than once if its worker dies after the effect and before completion, so its effects must be idempotent: send them through the effect outbox, whose key derives from the event identity.

## Consent and suppression

`ConsentStore` (SQLite, tenant-scoped, append-only: triggers abort `UPDATE` and `DELETE`). Two tables with different jobs:

* `consent_records`: `ConsentRecord`s keyed `(tenant, subject, channel, purpose)`: granted or revoked, with the evidence, the source and the binding that captured it. Nothing is inferred: no record, another channel, another purpose, an expired or revoked grant all decide *not consented*.
* `suppressions`: a blanket do-not-contact on a channel (or every channel) for any purpose, written by bounces, complaints, unsubscribes and an inbound STOP. Checked before consent. Lifting one needs evidence and is itself a record.

It is consulted at approval (`OutboundGuard.check_for_approval`) and again at execution, after the outbox claimed the effect and immediately before the provider call (`check_before_send`), so an opt-out after approval blocks the send. `send_email` takes an optional `ConsentGate` for the same check.

Existing mechanisms, kept as they were and now adapters (each takes an optional `consent=` store; without it nothing changes):

| Mechanism | Adapter behaviour |
|---|---|
| `SuppressionList` (`intelligence/email/bridge.py`) | `add` mirrors into the store; `contains` also reads from it |
| `SuppressionLedger` (`world/outreach.py`) | `suppress` mirrors (addresses, domains, tokens); `is_suppressed` also reads from it |
| `OptOutDetector` (`support_autonomy.py`) | `record(...)` detects and suppresses the subject on the channel; `opted_out(...)` feeds `ThreadState` |

None of the three has a production caller on the trunk (they are library or simulation code), so wiring them into a running service is future work. The private revenue agent keeps its own durable send ledger; sharing this store with it is a later task.

## Effect outbox

`EffectOutbox` (SQLite). One row per `(tenant, binding, idempotency key)`; the same key with different content raises `IdempotencyConflict`, and the same key on another binding is another effect.

```
pending -> unknown_outcome -> sent -> confirmed
                         \-> failed          (the provider refused, or the guard refused: it was never called)
unknown_outcome -> confirmed | failed(absent_at_reconcile)   via reconcile
```

The row leaves `pending` in its own committed transaction **before** the provider is called. A crash, timeout or lost answer therefore leaves `unknown_outcome`, and nothing sends that row again: `run_pending` only reads `pending`. `reconcile(effect_id, lookup)` calls a provider-specific lookup once per call: found -> `confirmed`; not found -> `failed` (`absent_at_reconcile`), never resent; inconclusive or a failing lookup -> still `unknown_outcome`. Only a person can release an absent effect (`release_for_retry`, recorded with who and why). The provider is handed a token derived from the effect id so a provider that dedups on one (Stripe) does too.

## Provider policy, window, quota

`connector_capabilities.yaml` has a `provider_policies:` section (whatsapp_business, messenger, instagram, telegram, gmail, stripe, hubspot), loaded into `runtime_contracts.integration.ProviderPolicy`: supported operations, sandbox or production, window rule, template classes with cost, quotas, cost model and a data-use class for each of raw messages, derived relationships, embeddings, caches, execution traces and runtime learning. Learning and training are excluded by default for every provider; a restricted provider cannot enable training at all. The numbers come from the providers' public documentation read on 2026-11-30 (cited per entry); a rule that is not published as a number (WhatsApp per-message prices) is not invented.

`PolicyEnforcer.evaluate` runs before approval (read-only; the answer carries window state, template class, cost and metering for the approval card) and again before the send, where the quota slot is taken in the transaction that checked it. A refusal names a code (`template_required`, `outside_window`, `quota_exceeded:<rule>` with a retry-after, `unsupported_operation`, `no_policy`). A provider with no policy is refused, not assumed. `mode` may be set on a second entry for a provider to add that mode's limits and fees; no mode is preferred.

Tier mapping (`integration/tiers.py`): connector 0 or 1 -> READ, 2 -> BOUNDED_WRITE, 3 -> CONSEQUENTIAL, 4 -> CRITICAL; a write is never READ; unknown tiers fail closed to CRITICAL; `human_required` -> MANDATORY.

## Connectivity bindings

A `ConnectivityBinding` carries provider, mode (`direct`, `self_hosted`, `managed`: none preferred or defaulted), a credential *reference* and who holds the credential. Rules:

* Under one `binding_id` the provider, mode and environment never change; another one is another binding.
* A standing grant is bound to the binding's authority fingerprint and, in the guard, to the binding the effect runs on. Any change of fingerprint, and any use on another binding, answers `binding_changed`.
* A consent grant remembers the binding that captured it. A send through another binding is refused (`binding_changed`) until the tenant records an explicit `carry_over(from, to)`. A grant captured outside any binding (an import, an owner entry) holds for all. **A revocation or suppression is never scoped to a binding.**
* `select_binding` never chooses between modes for the caller. `resolve_credential` reads the binding's own reference and raises `CredentialUnavailable`; it does not try the environment, another binding or a metered service. An environment fallback exists only as an explicit `EnvFallback(env_name, authorized_by, reason)` passed by the operator, and each use is audited with a warning.

The public repository had no `CONNECTIONS_ALLOW_ENV_SECRET_FALLBACK` (that variable belongs to the private enterprise connections service); this module is the Community implementation of the rule that service must follow.

## Idempotency store

`SqliteIdempotencyStore` implements the gateway's `begin/complete/abandon/seed` protocol. Select it with `AGENTIC_OS_IDEMPOTENCY_DB`; the production profile always uses it (default path beside `AGENTIC_OS_AUTHORITY_DB`, else the state directory); tests and development without the variable keep the in-memory store. Completed entries survive restarts. An in-flight claim left by a dead process is released after its lease only if it was a read; a write claim keeps answering `IN_PROGRESS` until `seed` (a reconciled result) or the TTL, so time alone never lets a write run twice. The desktop profile starts the sidecar without this variable today; setting it there is a launcher change and was not made.

## What I-4 adds

The outbound boundary and workflow W1 (lead to conversion): see [W1.md](W1.md). It makes the guard below the only way a registered capability can send or write at a provider, and runs one workflow on it.

## What I-3 adds

Standing authorization compiled into `AuthorityEnvelope` grants, approval cards, a provider status API and the business context keys: see [AUTHORIZATION.md](AUTHORIZATION.md). The `OutboundGuard` described below takes an optional `standing=` authorizer; without one the terms-only grant in `BindingStore` is used as before.

## Threat model

| Threat | Defence | Test |
|---|---|---|
| Forged delivery | HMAC or token over the raw bytes, constant-time, secret required | `test_a_forged_delivery_is_refused_and_leaves_no_state` |
| Replayed delivery | Durable dedup on `(provider, event id)`; timestamp tolerance where the scheme has one | `test_a_replayed_delivery_...`, `test_a_captured_signature_cannot_be_replayed_...` |
| Reordered or duplicated delivery | Nothing relies on order; dedup | `test_deliveries_may_arrive_reordered_and_duplicated` |
| Oversized body | Refused before MAC work | `test_an_oversized_body_is_refused_...` |
| Lost event at a crash | Commit before 2xx; pending rows survive restart | `test_an_event_accepted_but_unprocessed_at_a_crash_...` |
| Two workers, one event | Atomic claim, lease, fenced completion | `test_two_concurrent_workers_...`, `..._processes_...` |
| Poison event | Attempt budget, DLQ, explicit requeue | `test_a_poison_event_...` |
| Sending to someone who opted out | Consent checked at approval and at execution; suppression first | `test_opt_out_after_approval_blocks_the_send_at_execution` |
| Duplicate send after an unknown outcome | Claim before call; unknown never retried; reconcile | `test_an_unknown_outcome_is_never_retried_automatically` |
| Exceeding a provider window or quota | Policy table, slot taken atomically | `test_quota_refusal_...`, `test_concurrent_sends_cannot_both_take_the_last_slot` |
| Authority following a change of provider or mode | Standing grants and consent grants are bound to the binding | `test_switching_the_binding_requires_reauthorization_...`, `test_switching_the_binding_voids_the_grant_and_needs_a_fresh_authorization` |
| Silent fallback to a held or metered credential | No fallback; explicit audited opt-in | `test_a_missing_credential_never_falls_back_...` |
| Learning or training on restricted-provider data | Excluded by default; training refused for restricted providers | `test_the_policy_table_loads_..._exclude_learning` |

Not covered here: tampering with the SQLite files by a local administrator (they are mode 0600; the inbox exposes an `intact` check on stored bodies), denial of service by volume (there is a size limit but no per-provider rate limit on the route), and real provider behaviour that differs from the documentation the fixtures were written from.

## Running the tests

`tests/test_integration_webhooks.py`, `tests/test_integration_durable_inbox.py`, `tests/test_integration_foundation.py` (about 160 cases, a few seconds). Use a clean environment (`env -i` with an allowlist, `APPROVAL_SECRET` unset).
