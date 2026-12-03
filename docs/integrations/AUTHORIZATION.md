# Standing authorization, approval cards, provider status and context keys (phase I-3)

Everything on this page is **fixture-tested**: providers and connectivity checks are in-test fakes, nothing is sent, and no provider account was used. The machine-readable record is [`integration_status.yaml`](../../agentic_os/integrations/business/integration_status.yaml) (classes `fixture-tested`, `real-service-tested`, `provider-sandbox-tested`, `production-verified`; an item is promoted only by a recorded run of that class, never on mocks or simulators). Foundations it builds on: [FOUNDATION.md](FOUNDATION.md).

Community edition: one host, one tenant boundary per call. Per-user permissions on records and channels, resolving a webhook to a tenant and permission-aware retrieval are Enterprise and are not here.

## 1. Standing authorization

A person can let routine, bounded outbound work run without approving each message. There is one authority mechanism, `AuthorityEnvelope` grants (`agentic_os/mission/authority.py`). `integration/standing_authorization.py` **compiles** an owner-written `StandingPolicy` into an envelope; it adds no second mechanism.

### Policy format

| Field | Meaning |
|---|---|
| `policy_id`, `tenant`, `granted_by` | identity and who wrote it |
| `binding_id`, `binding_fingerprint` | the connection it is for and its authority fingerprint when written |
| `channel` | one channel (`whatsapp`, `email`, ...) |
| `recipient_selector` | one of `existing_customers`, `quote_recipients`, `appointment_participants`, `support_contacts` |
| `message_classes` | from the table below; nothing else is eligible |
| `operations` | explicit capability names (no patterns); each must be verified in the connector registry, a write, not `human_required`, and below the CRITICAL tier |
| `max_calls` | total calls over the policy's life (required) |
| `rate_calls`, `rate_window_s` | optional: at most this many per window |
| `spend_limit_minor`, `currency`, `per_action_cap_minor` | total spend and the most one action may cost, in minor units (integers) |
| `expires_at` | ISO 8601 with offset (required; there is no "never") |
| `quiet_hours` | `HH:MM` start and end and an IANA time zone; may wrap midnight |
| `mode` | `enforce` or `shadow` |

Routine classes (one table, `ROUTINE_CLASSES`): `acknowledgement`, `appointment_confirmation`, `appointment_reminder`, `approved_quote_followup`, `missing_info_request`, `agreed_action_reminder`, each with the consent purposes it may be sent under. A purpose such as `marketing` is never routine.

**Never satisfied by a standing grant** (`NEVER_AUTOMATIC`): `custom_pricing`, `discount`, `contractual_commitment`, `dispute`, `sensitive_financial`, `unusual_promise`. A policy naming one cannot be constructed, and every execution refuses a send that declares one (as its class or a content flag). A deterministic scan of the message text adds a refusal for an obvious discount, guarantee, dispute or overdue-payment wording; it can only add refusals. Operations at the MANDATORY tier (connector tier 4, `human_required`) cannot be compiled and are re-checked at execution.

### Compilation

One `Grant` per operation: `capability` = the operation; resource selectors for `binding_id`, `binding_fingerprint`, `channel`, `message_class`, `recipient_selector`, `purpose`, `currency`; `max_tier` = the operation's tier; `amount_param = cost_minor`, `max_amount` = the per-action cap, `max_total_amount` = the spend limit; `max_calls`; `rate_calls`/`rate_window_s`. The envelope has no delegation and expires with the policy. The enforcement point supplies the selector values (the binding as it is **now**, the effect's class, channel and purpose); the model supplies none.

### Binding

The binding's authority fingerprint covers tenant, provider, mode, credential reference, credential holder, environment, endpoint and metering terms. Any change makes the policy answer `standing_binding_changed`, and so does a send on another binding. Nothing transfers: a fresh authorization is a **new policy id** written against the new fingerprint, with a new spend ledger. No mode is preferred; `managed` is just a value.

### Enforcement points

`OutboundGuard` (constructed with `standing=`) checks, in this order, at approval (read-only) and again at execution after the outbox claimed the effect:

1. the binding exists for the provider (`unknown_binding`);
2. **consent**, tenant-scoped, purpose- and channel-specific, suppression first (`consent_*`), checked independently of the grant;
3. **provider policy** (`unsupported_operation`, `outside_window`, `template_required`, `quota_exceeded:*`, `no_policy`), also independent;
4. **standing authorization** (below);
5. at execution only: the provider quota slot, taken in the transaction that checked it. A refusal here returns the standing reservation.

Standing checks, in order (code prefix `standing_`): `no_policy`, `revoked`, `killed`, `expired`, `binding_changed`, `operation_not_granted`, `never_automatic`, `message_class_required`, `class_not_eligible`, `class_not_granted`, `purpose_not_routine`, `mandatory_tier`, `channel_not_granted`, `recipient_required`, `recipient_not_selected`, `quiet_hours`, `cost_unknown`, `currency_mismatch`, then the authority ledger: `cost_cap_exceeded`, `spend_exhausted`, `call_limit`, `rate_limit`.

**Atomic accounting.** At execution the call, spend and rate allowance is reserved with `reserve_lease`, keyed by the effect id, in the durable ledger (one `BEGIN IMMEDIATE` transaction), so concurrent sends cannot overspend and a retry is not counted twice. After the provider answers the reservation is settled (sent), returned (the provider definitely refused, or the guard refused before the call) or kept (unknown outcome, until `reconcile` says what happened). Immediately before the provider call `begin_dispatch` re-reads revocation, kill switch, expiry and binding, then takes the single-use dispatch door.

**Revocation and the kill switch.** `revoke` (permanent; also revokes the envelope in the shared store) and `kill`/`resume` (per policy or `*` for the tenant) are read on the next check by every process, and are appended to a hash-chained, append-only event log (`verify_chain`). Every allow and refusal is recorded with its code.

**Shadow mode.** A policy in `shadow` runs the same evaluation without reserving anything, records `shadow_allow`/`shadow_deny` with the code, and authorizes nothing (`standing_shadow`). `shadow_evaluate` records what the policy would have done for a send a person is deciding; `shadow_report` summarises it; `set_mode` promotes it, recorded with who and why.

**Cost.** For a provider that charges, a send whose price is not stated is refused (`cost_unknown`): a spend limit cannot be enforced against an unknown price. The sender states `cost_minor` and `cost_declared=True`; the WhatsApp table carries no per-message price on purpose.

## 2. Approval cards

`integration/approval_card.py` builds the data for an external-communication approval: `schema`, recipient (masked, with a digest), `binding` (id, provider, **mode**, environment, holder, fingerprint prefix), `cost` (estimate, currency, who meters it, where the figure came from), `window`, `template` (class, required, status), `consent` (status, reason, purpose), `provider_policy` (allowed, code, restricted, policy version), `standing_authorization` (covered, code, shadow), `blocking`, `warnings`, `sendable_as_it_stands`. It reads the same stores the guard enforces with, in their read-only form; rendering reserves and records nothing. Template status at the provider is `unknown` unless the caller verified it. `InboxApprovalStore(card_provider=ExternalCommsCards(guard))` attaches the card to the parked request; without a provider the inbox view is unchanged. The card is a snapshot (`as_of`): the guard checks again at execution.

## 3. Provider onboarding and status

`integration/provider_status.py` and `provider_status_route.py`. For each connection: credentials present (the value is never read into an answer, stored or returned), the last connectivity check and **what it ran against** (`fixture`, `simulator`, `real_service`, `provider_sandbox`, `production`; only a real source counts as evidence for the binding's environment), required and granted scopes, each provider approval with its source (`owner_attested` or `connection_check`), operations with tier and whether a standing grant could ever cover them, costs (provider fees; whether the connection itself is metered), sandbox or production, mode, the integration status class read **only** from `integration_status.yaml` (the weakest recorded aspect), and a `setup` section with one entry per missing prerequisite (`credential_missing`, `no_connectivity_check_available`, `connectivity_not_checked`, `connectivity_failed`, `connectivity_unverified_against_real_service`, `scope_missing:<s>`, `scopes_unverified`, `approval:<id>`, `metering_terms_missing`, `provider_policy_missing`, `environment_not_supported`) and `ready_for` per environment. What each provider needs of an account is the `provider_onboarding` section of `connector_capabilities.yaml`, with the page it was read from or "not verified".

Routes (all behind the control token, opt-in with `AGENTIC_OS_INTEGRATIONS_STATUS=1`): `GET /api/integrations/providers`, `GET /api/integrations/bindings`, `GET /api/integrations/bindings/{id}/status`, `POST .../check`, `POST .../attestations`. The tenant is the `tenant` query parameter.

**No automatic fallback to paid connectivity.** `resolve_for_use` returns the requested binding or raises `SetupNeeded`. It moves to another binding only when the caller names it and, if that connection is metered by anyone (managed mode, a managed holder or a cost model), only under a `PaidConnectivityAuthorization` naming exactly that pair, unexpired, unrevoked and within a cost cap that is spent atomically per use. Consent and standing policies do not follow a fallback.

## 4. Context keys

`integration/context_keys.py` declares the keys through `ContextSupport`/`ContextKey`; `integration/proposals.py` holds the deterministic handlers that read them, and a test holds the two together (a key nothing reads is not declared).

| Key | Role | Read by |
|---|---|---|
| `business.hours`, `comms.quiet_hours` | constraint | send timing, slots |
| `comms.max_per_week`, `approve.over` | constraint (smaller wins) | outreach |
| `comms.channel_order`, `comms.tone`, `comms.language`, `scheduling.slot_minutes`, `scheduling.buffer` | preference | outreach, slots |
| `comms.objective` | objective | shown as the reason; decides nothing |
| `qualify.criteria`, `escalate.rules` | convention | qualification, support |
| `terms.*` | glossary | drafts |
| `comms.sent_last_7d`, `proposal.amount`, `customer.timezone` | fact (evidence) | outreach |

Precedence: factual evidence outranks factual assertions (an entry that contradicts the application loses and is reported as a discrepancy), and evidence never overrides a person's objectives or constraints: a constraint is applied *to* the evidence. Consent, provider policy and authorization are not context: the guard and the authorizer take no context input, the enforcement modules do not import the context code (a test reads their source), and `user_context` reserves the roots `consent`, `suppression`, `standing`, `provider`, `binding`, `quota` and `connectivity` besides the approval, policy and credential roots. Every proposal carries `provenance` (entries applied, defaults, evidence read, discrepancies, skipped and overridden entries). A structured value that cannot be used blocks the proposal (`invalid_constraint`); it is never dropped.

### Bases

`agentic_os.user_context` is on `release/0.6.0` and not yet on `main`. The declarations import it lazily, so the integration package imports without it; `tests/test_integration_context_resolver.py` skips without it. Two further changes need the 0.6.0 tree: the reserved roots above in `user_context/model.py`, and registering the descriptors (`context_keys.register_all(registry)`, not done at import). Both are carried on the branch `feat/int-i3-context-on-0.6.0`.

## 5. What is fixture-tested, and what is not

Tested (`tests/test_integration_standing_authorization.py`, `..._approval_card.py`, `..._provider_status.py`, `..._context_keys.py`, `..._context_resolver.py`): compilation, refusals at write time, every refusal code above, revoke after approval, kill switch, expiry, spend exhaustion and its persistence across a restart, per-action cap, call and rate limits, concurrent use, opt-out after approval, binding switch, never-automatic classes (declared, flagged and by text), mandatory tier, provider window and quota in addition to the grant, unknown and rejected outcomes and reconcile, shadow mode, audit chain, card shape, status states, fallback authorization, routes, context precedence and provenance.

Not done, and not claimed:

* nothing runs against a real service, a provider sandbox or production; no connectivity check is registered by default, so every binding reports `no_connectivity_check_available` until one is;
* the authorizer is a library: no running service constructs one yet. The status routes are opt-in and mounted; the standing routes are not;
* a message's class is the sender's declaration plus a conservative English-only text scan, not a classifier. Keep policies narrow;
* recipient-selector membership is answered by a directory the integrator supplies; this repository has no customer registry, and with none the policy authorizes nothing;
* a guard refusal is terminal for that effect (a send blocked by quiet hours is not deferred; the workflow schedules the next attempt, and `propose_outreach` computes the earliest allowed time);
* the rate window is not previewed at approval time, only enforced at execution;
* the older terms-only grant in `BindingStore` remains for guards built without a standing authorizer;
* SQLite stores are single-host.
