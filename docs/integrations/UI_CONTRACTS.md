# The integration UI contract, `aos.integration-ui/v1`

Purpose: one JSON contract that the installed app's Projects UI renders for every integration workflow (W1 lead follow-up, W2 Chatwoot inbox, W3 VibexGen to Postiz publishing, W4 appointments, and whatever follows). A screen is generic over **capability, provider, channel and role descriptors**; it contains no workflow's name. A new workflow adds descriptors, context-key schemas and a timeline provider; it does not add a screen and it does not add a route.

Status: everything here is **fixture-tested** (simulated providers on loopback). Nothing has run against a real service, a provider sandbox or production, and no screen or route in this contract changes that (see [`integration_status.yaml`](../../agentic_os/integrations/business/integration_status.yaml)). Foundations: [FOUNDATION.md](FOUNDATION.md), [AUTHORIZATION.md](AUTHORIZATION.md), [CONTRACTS.md](CONTRACTS.md), [W1.md](W1.md).

Community edition: one host, one tenant boundary per call (`TENANT = "local"` for the installed app). Per-user permissions are Enterprise and are not here.

Code: `agentic_os/integration/ui_contract.py` (descriptors, schemas, vocabularies), `agentic_os/integration/ui_api.py` (routes and the backend interface), `agentic_os/integration/w1_service.py` (W1's backend; its `/api/integrations/w1/...` routes stay and delegate to the generic ones).

## 0. How a UI uses it

1. `GET /api/desktop` says which families the installation has (`"integrations": true`, set when the generic routes are mounted). The Integrations screens are offered only then, the same rule as `context: true`.
2. `GET /api/integrations/v1/descriptors` says which **features** are on (`policies`, `grants`, `kill_switch`, `receipts`, `reconcile`, `bindings`, `credential_write`, `routes`, `paid_authorizations`, `provider_status`, `timelines`, `context_schemas`) and lists the capabilities, providers, channels, roles, message classes and vocabularies. A screen whose feature is off is not shown, or is shown as "not available in this installation" with the reason; it is never filled with sample data.
3. Forms (a context entry, a standing policy, a binding, a switch) are built from `aos.ui-schema/v1` schemas the server sends (section 3), and validated twice: by the UI from the schema (fast, friendly) and by the server (authoritative, same messages).
4. Every change is a human action in the person's own session. The UI never sends a request on its own initiative that changes anything.

## 1. Conventions

### 1.1 Envelope, versioning

Every response body from `/api/integrations/v1/` is a JSON object carrying `"schema": "aos.integration-ui/v1"` and a `"kind"` (`descriptors`, `list`, `policy`, `receipt`, ...). A change that removes or renames a field, or changes a meaning, is `v2` under a new prefix; adding a field or a value to a closed vocabulary the UI must tolerate is not a new version. A UI renders an **unknown vocabulary value** with its raw id as the label and the neutral tone, never as an error, and ignores unknown fields.

Money is an integer in minor units with an ISO 4217 `currency` beside it (`{"amount_minor": 250, "currency": "USD"}` where a pair is natural, otherwise `*_minor` with a sibling `currency`). Times are ISO 8601 with offset for people-written values (`expires_at`) and epoch seconds (`*_at`, number) for recorded events; a UI formats both in the person's locale and zone.

### 1.2 Authorization, session, CSRF (the existing conventions, unchanged)

These routes are mounted only behind the desktop's local capability gate (`agentic_os/local_capability.py`) and follow `desktop_api.py` and `context_api.py`:

| Rule | How it is enforced |
|---|---|
| Only the person who opened the app | every handler calls `require_local_person(request)`: no gate-validated session (`SESSION_SCOPE_KEY`) is `401 session_required`, whatever else the request carries |
| No agent access | a connected agent's bearer reaches only `/api/agent-gateway/`; every route here is registered `human_only` (`RoutePolicy(..., "human_only", permission="writes:decide")`), so a gateway principal, a service or a mission never stands in for the person. A local agent cannot be granted any of these (`local_agents.GRANTABLE` is read-only) |
| CSRF | the session is a header (`X-Agentic-Session`), not a cookie; every non-GET also needs `X-Agentic-CSRF`; the gate refuses a cross-origin `Origin`, a foreign `Host` and cross-site fetches |
| Who is recorded | `person:<principal>` is the `actor` of every change in the stores' hash-chained logs; a body never names the actor |
| Unknown fields | refused (`422 unknown_field`); a body is a JSON object of at most 64 KB |
| Secrets | a credential value is accepted by exactly one route (`PUT .../credential`), write-only, never echoed, logged or returned; every other route returns `credential: {present: true|false, ref: "<name>"}` |

The routes that change something are listed in `agentic_os/integration/ui_contract.py` as `ROUTES` (route, name, largest body) and `ui_api.mount` refuses a route that is not in the table, the way `context_policies.py` does.

### 1.3 Idempotent mutations

* Every POST that creates or acts accepts `Idempotency-Key` (8 to 128 of `A-Za-z0-9._:-`). The first answer is stored for 24 hours under (route, key, SHA-256 of the body). The same key and body replays the stored answer with `Idempotent-Replay: true` and does nothing again; the same key with a different body is `409 idempotency_conflict`. The UI generates one key per user action (per dialog open), not per click, so a double click or a retry after a lost response is harmless.
* Independently of the header, each mutation is naturally idempotent where the stores allow it: creating a policy with an id that already holds identical content answers `200` with `created: false`; revoking a revoked policy, pausing a paused one, turning the kill switch to the state it is in, and reconciling a settled effect all answer the current state and change nothing.
* A mutation that is refused changes nothing and is not stored for replay (a retry after fixing the cause is a new attempt).

### 1.4 Errors

HTTP status plus the body the app's routes already use (`HTTPException(status, {...})`, so the JSON is `{"detail": {...}}`):

```json
{"detail": {"error": "invalid", "detail": "What is wrong, in a sentence a person can act on.",
            "fields": [{"path": "/criteria/0/weight", "code": "max", "message": "A weight is from 1 to 100."}],
            "retryable": false}}
```

| status | `error` | meaning |
|---|---|---|
| 401 | `session_required` | no session of the person |
| 404 | `not_found` | no such policy, effect, binding, role, schema key; also a route whose family is off |
| 409 | `conflict`, `stale`, `idempotency_conflict`, `policy_exists`, `binding_exists`, `stale_preview`, `confirmation_required`, `not_releasable`, `nothing_to_reconcile` | the state is not what the request assumed; `detail` says what it is now |
| 422 | `invalid` (with `fields`), `unknown_field`, `refused` (the domain refused it, `code` carries the stable refusal such as `never_automatic`), `setup_needed`, `paid_connectivity_not_authorized` | the request is well formed but cannot be done |
| 429 | `rate_limited` | reserved |
| 502 | `reconcile_failed` | the provider could not be asked; nothing was sent again; `retryable: true` |

`fields[].path` is a JSON Pointer into the request body; `code` is a stable id from the schema's `messages` table; `message` is plain language and is what the UI shows beside the field. A refusal that came from an enforcement module (`standing_*`, `consent_*`, `quota_exceeded:*`) keeps its stable `code` and its reason in `detail`. `retryable` is true only where trying the same request later can succeed.

### 1.5 Pagination

Lists take `limit` (1 to 200, default 50) and an opaque `cursor`, and answer:

```json
{"schema": "aos.integration-ui/v1", "kind": "list", "items": [...], "next_cursor": "c2", "total": 137, "as_of": 1764500000.0}
```

`next_cursor` is `null` on the last page. Order is documented per route (newest first for receipts and activity). A cursor from another list or an old one is `422 invalid` (`code: "bad_cursor"`). `total` is present when it is cheap to give. Lists that are small by construction (descriptors, roles, bindings of one installation) are not paginated and say `"next_cursor": null`.

### 1.6 Polling

There is no push channel. A screen refreshes on focus, after its own action, and, only while it shows a `pending` or `unknown_outcome` receipt, every 5 seconds (stopping on a hidden tab). `as_of` on every read says how old it is.

## 2. Descriptors: `GET /api/integrations/v1/descriptors`

```json
{
  "schema": "aos.integration-ui/v1", "kind": "descriptors", "tenant": "local",
  "features": {"policies": true, "grants": true, "kill_switch": true, "receipts": true, "reconcile": true, "bindings": true,
               "credential_write": true, "routes": true, "paid_authorizations": true, "provider_status": true,
               "timelines": true, "context_schemas": true},
  "capabilities": [{"id": "comms.send", "label": "Send a message", "summary": "...", "effect": "external_communication",
                    "approval": "mandatory", "card": "external_communication", "standing_authority": "standing_policy", "roles": ["messaging.email"]}],
  "providers":    [{"id": "gmail", "label": "Gmail", "channels": ["email"], "operations": ["email.message.send"],
                    "modes": ["direct", "self_hosted", "managed"], "environments": ["sandbox", "production"],
                    "onboarding": {"required_scopes": [], "approvals": [], "scopes_note": ""}}],
  "channels":     [{"id": "email", "label": "Email", "recipient": {"kind": "email", "label": "Email address", "masked_example": "a***@example.com"},
                    "quiet_hours": true, "templates": false}],
  "roles":        [{"id": "messaging.email", "label": "Email to your customers", "capabilities": ["comms.send"], "providers": ["gmail"]}],
  "message_classes": [{"id": "missing_info_request", "label": "Asking for a missing detail", "description": "...", "purposes": ["service"]}],
  "never_automatic": [{"id": "discount", "label": "A discount"}],
  "recipient_selectors": [{"id": "inbound_leads", "label": "People who wrote to you first", "description": "..."}],
  "connectivity_modes": [{"id": "direct", "label": "Your own account", "description": "..."},
                         {"id": "self_hosted", "label": "A server you run", "description": "..."},
                         {"id": "managed", "label": "A managed service", "description": "..."}],
  "timelines": [{"kind": "lead", "label": "Leads", "subject_label": "Lead"}],
  "vocabularies": {"policy_state": [...], "receipt_state": [...], "setup_state": [...], "authority_kind": [...]}
}
```

* **capability**: `effect` is one of `external_communication`, `record_write`, `publication`, `booking` (closed; an unknown one renders as `record_write`). `card` names the typed approval card (section 5) or `generic`. `standing_authority` is which kind of standing authority could ever cover it: `standing_policy` (routine communication), `terms_grant` (record writes) or `null` (nothing; a person decides each time). `roles` lists the roles whose work it is.
* **providers/channels/roles** are data, not code. A role is a place in a workflow that a connection fills (`crm`, `messaging.email`, `chat.inbox`, `social.publish`, `calendar`); a role lists the providers that may fill it. The UI offers a choice only among a role's providers.
* **connectivity_modes** lists all three in enum order with equal weight. There is no `recommended`, `default` or `preferred` field, and the UI does not order or style one mode above another. `managed` is a value like the others.
* **vocabularies** give each state id a plain-language `label`, a `tone` (`neutral`, `good`, `attention`, `bad`) and a one-line `help`. The UI uses them for chips and filters, so a new state needs no UI change.

## 3. Context-key schemas: `aos.ui-schema/v1`

`GET /api/integrations/v1/context-schemas` lists, for every key the workflows read, the form to edit it. It complements `GET /api/context/declarations` (which says which capability uses which key) and does not replace the entry routes: entries are still saved with `POST /api/context/entries` and `PUT /api/context/entries/{id}`.

```json
{"schema": "aos.integration-ui/v1", "kind": "context_schemas", "keys": [{
   "key": "qualify.criteria", "title": "What makes a good lead", "kind": "convention", "role": "convention",
   "capabilities": ["acquisition.lead_qualification"], "multiple": true, "editable": true,
   "help": "One entry per criterion. Each criterion is checked against the lead and cited in the result.",
   "effect": "Each criterion is checked against the lead and cited in the result.",
   "value": { ...ui-schema... }, "example": {"id": "budget", "label": "Budget", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": true},
   "summary": "{label}: {when.field} {when.op} {when.value} (weight {weight})"}]}
```

`multiple: true` means each entry holds one value of the schema and a person adds several entries (criteria, rules). `editable: false` is a **fact** (`comms.sent_last_7d`, `proposal.amount`, `customer.timezone`): shown with its explanation, never offered as an input. A key with no schema in this list falls back to the generic editor of the context screens (free text or JSON for the value); the UI never refuses to show an entry because it has no schema.

### 3.1 The schema language

A JSON-Schema-like subset, a closed set of keywords so a UI can implement all of it:

| Keyword | Applies to | Meaning |
|---|---|---|
| `type` | all | `string`, `integer`, `number`, `boolean`, `object`, `array`, `string_list` (shorthand for array of strings, rendered as a tag list), `scalar_or_list` (see below) |
| `title`, `help`, `placeholder`, `default`, `required` (on a property: boolean; on an object: list of names) | all | labels and hints; plain language, written for the person |
| `unit` | number | words after the field: `minutes`, `per week`, `%`; or `{"currency_from": "currency"}` for minor-unit money |
| `minimum`, `maximum`, `step` | number | bounds |
| `minLength`, `maxLength`, `pattern`, `format`, `multiline` | string | `format` is one of `hhmm`, `timezone`, `identifier`, `email`, `iso_datetime`, `currency`, `locale` |
| `enum` | string, integer | `[{"value": "mon", "label": "Monday", "help": ""}]`: rendered as a select, radio group or chips |
| `properties` (ordered), `additionalProperties` (always false), `layout` | object | fields in order; `layout: {"group": "When", "inline": ["start", "end"]}` groups and puts short fields on one row |
| `items`, `minItems`, `maxItems`, `itemLabel`, `uniqueBy` | array | a repeatable group, with an Add and a Remove control; `itemLabel` is a template for the collapsed header |
| `tuple` | array | a fixed-length array whose `items` is an ordered list of schemas (an opening and a closing time), with `labels`; `ordered: true` means the first must sort before the second (message code `order`) |
| `keys`, `values` | object | a map keyed by an enum (`{"mon": [...]}`) instead of named `properties`: `keys: {enum: [...]}`, `values: <schema>`; rendered as one row per key with Add and Remove |
| `readOnly`, `optional`, `suggestions`, `allow`, `alwaysNeedsYou`, `credentialWrite` | any | `readOnly`: shown, not editable; `optional`: the whole group may be left out; `suggestions`: values to offer in a free-text list; `allow`: extra literal values a `format` also accepts (`recipient` for a time zone); `alwaysNeedsYou`: what a selection can never include, listed beside it; `credentialWrite`: this installation accepts a credential value (section 8.1) |
| `visibleWhen` | any property | `{"path": "../op", "in": ["in", "contains"]}`: shown only when a sibling has one of these values |
| `messages` | any | `{"max": "A weight is from 1 to 100.", "required": "Say what this is called."}` keyed by the failing rule (`required`, `type`, `min`, `max`, `minLength`, `maxLength`, `pattern`, `format`, `enum`, `minItems`, `maxItems`, `unique`, or a key's own code such as `bad_hours`) |
| `x-parse` | `scalar_or_list` | `"typed_text"`: the UI shows one text box and sends a number for text that is a plain number, a boolean for `true`/`false`, and, when the sibling `op` is `in`, a list from comma-separated text; otherwise a string |

`days: {"mon": [["09:00","17:00"]]}` (a map keyed by an enum) is described with `"type": "object", "keys": {"enum": [...]}, "values": {array of range}` and rendered as a weekly grid; the shorthand `{days: [..], open, close}` that the validator also accepts is **not** what the form writes (it writes the full form).

### 3.2 Server validation: `POST /api/integrations/v1/context-schemas/validate`

Body `{"key": "...", "value": ...}`. Answers `200 {"ok": true, "value": <normalized>, "errors": []}` or `200 {"ok": false, "errors": [{"path": "/when/op", "code": "enum", "message": "..."}]}` (a validation result is a normal answer, not an HTTP error; it changes nothing and is not stored). It runs the capability's own validator (`validate_criterion`, `normalize_hours`, ...), so it can never disagree with save. The UI calls it on blur of an object-valued field and always before enabling Save; Save itself is still checked by the context routes, whose refusal (`422`, `error: bad_criterion`, ...) the UI maps to the same message area.

## 4. Standing authorization

"What Sidekick is allowed to do on its own." There are two kinds of standing authority, both listed by the same screens:

* a **standing policy** (`aos.standing-policy/v1`): routine, bounded outbound communication (compiled to an authority envelope; spend, calls, rate, quiet hours, expiry);
* a **terms grant** (`aos.terms-grant/v1`): a bounded allowance for record writes on one connection (operations, calls, spend, expiry).

Both are immutable once written. **Modification is a revision**: a new one, with a new id and fresh counters, written against the connection as it is now, and the old one revoked in the same action. The UI says so before the person confirms.

### 4.1 The policy object

```json
{"schema": "aos.integration-ui/v1", "kind": "policy", "policy": {
  "policy_id": "pol_ab12cd", "authority": "standing_policy",
  "state": "active", "mode": "enforce",
  "binding": {"binding_id": "b-mail", "provider": "gmail", "provider_label": "Gmail", "mode": "direct", "environment": "sandbox"},
  "channel": "email", "recipient_selector": "inbound_leads", "message_classes": ["missing_info_request"], "operations": ["email.message.send"],
  "limits": {"max_calls": 5, "calls_used": 1, "calls_left": 4, "spend_limit_minor": 0, "spent_minor": 0, "spend_left_minor": 0, "currency": "USD",
             "per_action_cap_minor": 0, "rate_calls": null, "rate_window_s": 3600},
  "quiet_hours": {"start": "21:00", "end": "08:00", "timezone": "Europe/Berlin"},
  "expires_at": "2026-12-31T00:00:00+00:00", "granted_by": "person:local-owner", "created_at": 1764500000.0, "note": "",
  "needs_reauthorization": false, "replaced_by": null, "replaces": null}}
```

`state` (vocabulary `policy_state`): `active`, `shadow` (evaluates and records, authorizes nothing), `paused` (the per-policy kill switch is on), `halted` (the tenant kill switch is on), `expired`, `revoked`, `needs_reauthorization` (the connection changed since it was written; it authorizes nothing). Precedence when several hold: `revoked`, `halted`, `paused`, `expired`, `needs_reauthorization`, `shadow`, `active`. A terms grant has the same shape with `authority: "terms_grant"`, `operations`, `limits` and no `channel`, `recipient_selector`, `message_classes` or `quiet_hours`.

### 4.2 Routes

| Route | Body | Answer |
|---|---|---|
| `GET /policies?binding_id=&state=&authority=&limit=&cursor=` | | list of policies (newest first) |
| `GET /policy-schema?authority=standing_policy&binding_id=` | | the form (`aos.ui-schema/v1`) for creating one, with enums filled from that connection's provider: its channel, the operations a standing policy may cover (verified, writes, below the mandatory tier), the routine message classes, the recipient selectors, the currency |
| `POST /policies` | the form's value: `binding_id`, `authority`, `policy_id?`, `channel`, `recipient_selector`, `message_classes[]`, `operations[]`, `max_calls`, `spend_limit_minor`, `per_action_cap_minor?`, `currency`, `rate_calls?`, `rate_window_s?`, `quiet_hours?`, `expires_at`, `mode?`, `note?` | `201` the policy (`created: true`), `200` when the same id holds identical content |
| `GET /policies/{id}` | | the policy plus `events` (the log: who did what, when, why) |
| `POST /policies/{id}/revise` | the fields to change (all others carry over) and `reason?` | `201 {policy: <new>, replaced: <old, revoked>}`; if the new one is refused, nothing is revoked |
| `POST /policies/{id}/revoke` | `{reason?}` | the policy; permanent |
| `POST /policies/{id}/pause`, `/resume` | `{reason?}` | the policy; per-policy kill switch (reversible) |
| `POST /policies/{id}/mode` | `{mode: "shadow" | "enforce", reason}` | the policy; recorded with who and why |
| `GET /policies/{id}/activity?limit=&cursor=` | | what ran under it, newest first: `{effect_id, at, outcome: allowed|refused|shadow_allow|shadow_deny, code, cost_minor, currency, message_class, receipt_state, recipient}` with the receipt link |
| `GET /policies/{id}/shadow-report` | | `{evaluated, would_allow, would_spend_minor, by_code}` for a shadow policy |

`authority: "terms_grant"` uses the same routes (`/policies` is the unified list); its create body is `binding_id`, `operations[]`, `max_calls`, `spend_limit_minor`, `currency`, `expires_at`. A policy naming a never-automatic class, an operation that is not verified and standing-eligible, a missing expiry, an unlimited total or a currency mismatch is refused with `422 refused` and the stable code from `PolicyRefused` or `IntegrationContractError`; the UI shows the reason and keeps the form.

Rules the UI must keep: an **expiry is required** (the form defaults to 30 days and has no "never"); a spend limit of `0` is shown as "no spending allowed" (free sends only); a total number of messages is required; a never-automatic class is not selectable and is listed under "always needs you".

### 4.3 Kill switch and usage

| Route | Body | Answer |
|---|---|---|
| `GET /kill-switch` | | `{halted, since, by, reason, affects: {active_policies, grants, waiting_approvals}}` |
| `POST /kill-switch` | `{on: true|false, reason?}` | the same object; **on** halts the tenant at the next check (per-action approvals, every standing policy and every terms grant, and the governed writes); **off** lifts the halt (a policy a person paused on its own stays paused). Setting the state it is already in is a no-op |
| `GET /usage` | | `{groups: [{currency, spent_minor, spend_limit_minor, calls_used, max_calls, policies}], halted, expiring_soon: [{policy_id, expires_at}], needs_reauthorization: [policy_id]}`: totals of the active standing authority, per currency |

The kill switch is reachable from every integrations screen (a persistent control in the screen header, keyboard reachable, confirmed with one extra step because it stops work, not because it is dangerous to switch off).

## 5. Approval cards

Approvals stay where they are: `GET /api/approvals`, `GET /api/approvals/{source}/{id}`, `POST /api/approvals/{source}/{id}/decision` (the shared `ApprovalCenter`; its decision refuses a changed card by digest, and its authorization is `desktop_api`'s). This contract adds one optional field to the card JSON the UI already receives:

```json
{"source": "outbound", "id": "...", "title": "...", "state": "pending", "digest": "...", "changes": [{"label": "...", "value": "..."}],
 "typed": { ...typed card... }}
```

`typed` is `null` for a card that has no typed form; the UI then renders `changes` as label and value rows, exactly as it does today (the **generic fallback**, always available and always complete: every fact in `typed` is also a row in `changes`). A UI renders a typed form only for a `typed.schema` it knows, and falls back to the rows for any other.

### 5.1 `aos.approval-card/external-communication/v1`

The data `approval_card.build_card` builds (read-only: rendering reserves and records nothing), with three fields added by the approval source:

| Field | Content | How the UI shows it |
|---|---|---|
| `recipient` | `{display, digest}`: **masked** (`a***@example.com`, `+49 *** ***12`); the full address is never in the JSON | "To" |
| `channel`, `message_class`, `operation` | ids; labels from the descriptors | "How" and "Kind of message" |
| `message` | `{text, subject_line, message_class, template: {class, required, status}}` | the message in a quoted block, exactly as it will be sent; the template status in words |
| `binding` | `{binding_id, provider, mode, environment, holder_kind, authority_fingerprint}` | "Sent through": provider, mode in words, environment |
| `cost` | `{estimate_minor, currency, metered_by, estimate_known, source}` | "What it costs": an amount, who bills it, and "not known" when it is not, never a zero for unknown |
| `window` | `{applies, in_window, window_hours, outside_window_rule, opt_in_required}` | "Provider window" |
| `delivery` | `{not_before_iso, send: "now" | "scheduled", quiet_hours: {...} | null, within_quiet_hours}` | "When it goes" |
| `consent` | `{status, reason, purpose, channel, record_id}` | "Their consent": granted, refused or not applicable, and why |
| `provider_policy` | `{allowed, code, reason, restricted, policy_version}` | "The provider's rules" |
| `standing_authorization` | `null` or `{policy_id, covered, code, shadow, would_allow, reason}` | one line of "Authorization" |
| `authorization` | `{kind: "per_action" | "standing_policy", approving: "this message only", standing: {policy_id|null, covered, code, reason}, shadow_policy_id|null}` | **the applicable authorization**: "Your approval of exactly this message" and, below it, whether a standing permission would cover such a message and, if not, the plain reason |
| `blocking`, `warnings` | stable codes | a list under the card; `blocking` also disables **Approve** (the card's `decisions` already omits `approve`) |
| `sendable_as_it_stands` | boolean | |
| `as_of` | epoch seconds | "as of" under the card: it is checked again at the moment of sending |

Labels for codes (`consent_opted_out`, `outside_window`, `template_required`, `quota_exceeded:*`, `standing_never_automatic`, ...) come from `vocabularies.codes` in the descriptors (`{code, label, help}`), with the raw code as the fallback.

Digest and decision: the **Approve** and **Reject** controls send the card's `digest` unchanged, as today; a refusal for a changed digest is `409` and the UI reloads the card and says what changed.

## 6. Receipts, outbox states, reconcile, release

A receipt (`aos.outbound-receipt/v1`) is the record of one effect. The list and the detail add a few UI fields; nothing about the receipt is a second source of truth.

### 6.1 The object

```json
{"schema": "aos.integration-ui/v1", "kind": "receipt", "receipt": {
  "effect_id": "...", "state": "unknown_outcome", "code": "outcome_unknown", "executed": false, "outcome_known": false,
  "operation": "email.message.send", "capability": "comms.send", "binding": {"binding_id": "b-mail", "provider": "gmail", "mode": "direct"},
  "recipient": "a***@example.com", "channel": "email", "provider_ref": "",
  "authority": {"kind": "standing_policy", "id": "pol_ab12cd", "label": "Standing permission pol_ab12cd"},
  "cost": {"amount_minor": 0, "currency": "USD"}, "attempts": 1, "entry_point": "webhook",
  "created_at": 1764500000.0, "as_of": 1764500090.0,
  "allowed_actions": ["reconcile"], "next": "reconcile_before_any_retry", "title": "Message to a***@example.com"}}
```

`state` (vocabulary `receipt_state`):

| `state` | Meaning | `allowed_actions` |
|---|---|---|
| `pending` | claimed or waiting for approval or for its turn; not yet answered by the provider | `[]` |
| `sent` | the provider accepted it | `[]` |
| `confirmed` | the provider's own record confirmed it (a reconcile or a delivery receipt) | `[]` |
| `unknown_outcome` | the call left and the answer is not known (timeout, a crash after the claim). Nothing resends it | `["reconcile"]` |
| `failed` | `code` says why: `rejected` (the provider refused), `absent_at_reconcile` (a reconcile found no trace) | `["release"]` only for `absent_at_reconcile`; otherwise `[]` |
| `refused` | the boundary refused before calling the provider (consent, halt, revoked, quota, ...); `code` is the stable refusal | `[]` |

`authority.kind` (vocabulary): `approval` (a person approved exactly this), `standing_policy`, `terms_grant`.

### 6.2 Routes

| Route | Body | Answer |
|---|---|---|
| `GET /receipts?state=&binding_id=&authority_kind=&policy_id=&limit=&cursor=` | | list, newest first, plus `counts: {state: n}` for the filter chips |
| `GET /receipts/{effect_id}` | | the receipt plus `trail`: the audit rows for the effect (`seq`, `at`, `phase`, `code`, `entry_point`, `principal`) and `log` (the outbox's own events) |
| `POST /receipts/{effect_id}/reconcile` | `{}` | asks the provider once what happened to an `unknown_outcome` effect; the answer is recorded; a lookup that cannot say leaves it `unknown_outcome` (the response says `changed: false` and why). **Nothing is ever resent by this call.** `409 nothing_to_reconcile` for any other state |
| `POST /receipts/{effect_id}/release` | `{reason}` (3 to 200 characters, required) | only for `failed/absent_at_reconcile`: records who and why, restores the one approval it spent, and lets the same effect be asked for again. **It sends nothing**: the retry is an ordinary request by the workflow, which takes a fresh reservation. `409 not_releasable` otherwise |
| `POST /receipts/reconcile-all` | `{}` | reconciles every `unknown_outcome` effect, once each: `{reconciled: {effect_id: state}}` |

Never auto-retry: no route, scheduler or UI action retries an effect whose outcome is unknown. The only path from `unknown_outcome` to a second attempt is reconcile found it absent, then a person releases it with a recorded reason, then the workflow asks again.

## 7. Timelines (what happened to one subject)

A workflow registers a **timeline provider** for a kind of subject (`lead`; W2 `conversation`; W3 `post`; W4 `appointment`). The screen is the same.

| Route | Answer |
|---|---|
| `GET /timelines/{kind}?q=&limit=&cursor=` | subjects: `{id, label, state, state_label, updated_at}` |
| `GET /timelines/{kind}/{id}` | `{subject: {id, label, state, summary: [{label, value}]}, events: [{seq, at, kind, title, detail: [{label, value}], tone, ref: {kind: "receipt"|"approval"|"policy", id} | null}]}`, oldest first |

`title` and `detail` are sentences and label/value rows produced by the backend (so the UI has no workflow vocabulary); an event kind the backend has no wording for is shown with its humanised id. A `ref` links to the receipt, approval or policy involved.

## 8. Connectivity: bindings, roles, switching, paid connectivity, onboarding

### 8.1 Bindings (`aos.integration-binding/v1`)

```json
{"binding_id": "b-mail", "provider": "gmail", "provider_label": "Gmail", "mode": "direct", "environment": "sandbox",
 "holder": {"kind": "customer", "id": "owner"}, "base_url": "", "credential": {"present": true, "ref": "ref/mail"},
 "metered": false, "cost_model_ref": "", "fingerprint": "rcv1:ab12...", "roles": ["messaging.email"],
 "authorizations": {"policies": 1, "grants": 0, "needs_reauthorization": 0},
 "setup": {"state": "setup_needed", "ready_for": {"sandbox": false, "production": false}, "needed": [{"code": "...", "label": "...", "state": "needed", "detail": "...", "blocks": ["sandbox"], "who_can_act": "owner"}]},
 "status": { ...the existing provider status document, unchanged... }}
```

`setup`, `status` and everything under them are `ProviderStatusService.status(...)` verbatim: credential present, last connectivity check **and what it ran against** (`fixture`, `simulator`, `real_service`, ...), scopes, provider approvals and who attested them, operations, costs, the integration status class from `integration_status.yaml`, and one `needed` entry per missing prerequisite with `who_can_act` (`owner`, `provider`, `product`). A binding with no connectivity check available says `no_connectivity_check_available` and is shown as unconfirmed, never as ready.

| Route | Body | Answer |
|---|---|---|
| `GET /providers` | | the provider catalog (what each provider needs of an account, before any connection exists) |
| `GET /bindings` | | `{items: [binding]}` |
| `GET /bindings/{id}` | | the binding |
| `GET /binding-schema?provider=` | | the form for creating or editing a binding (`aos.ui-schema/v1`): `provider` (enum from descriptors), `mode` (enum of the three, equal weight, no default), `environment`, `holder_kind`, `holder_id`, `base_url`, `credential_ref`, `cost_model_ref`; for an existing binding the fields that cannot change under one id (`provider`, `mode`, `environment`) are `readOnly: true` |
| `POST /bindings` | the form value (`binding_id?`) | `201` the binding; `409 binding_exists` when the id exists with another provider, mode or environment ("create a new connection instead") |
| `PUT /bindings/{id}` | the changeable fields | the binding plus `voids: [{kind, id, label}]`: a change to a field in the authority fingerprint (holder, credential reference, endpoint, cost model) makes every policy and grant written for it `needs_reauthorization`; the UI lists them and requires confirmation first (`confirm_voids: true` in the body, without it `409 confirmation_required` with `voids`) |
| `PUT /bindings/{id}/credential` | `{value}` | `{credential: {present: true}}`; write-only; the value is stored where the installation keeps its secrets and is never read back |
| `POST /bindings/{id}/check` | `{}` | runs the provider's connectivity check once (if one exists) and returns the binding |
| `POST /bindings/{id}/attestations` | `{item, state, evidence_ref?}` | the owner states where one of the provider's approvals stands; recorded with who |

### 8.2 Roles and switching

| Route | Answer |
|---|---|
| `GET /roles` | `{items: [{role, label, binding_id | null, candidates: [{binding_id, provider_label, mode, environment, metered, setup_state, authorizations}], history: [{binding_id, at, actor}]}]}` |
| `POST /roles/{role}/switch-preview` `{to_binding_id}` | what a switch would do, without doing it (below) |
| `POST /roles/{role}/switch` `{to_binding_id, preview_digest, paid_authorization?, reason?}` | does it |
| `POST /consent/carry-over` `{from_binding_id, to_binding_id, evidence_ref}` | records that the consent captured under the old connection holds for the new one (a person's statement, with evidence); nothing carries over otherwise |

The preview:

```json
{"schema": "aos.integration-ui/v1", "kind": "switch_preview", "role": "messaging.email",
 "from": {...binding summary...}, "to": {...binding summary...}, "preview_digest": "sha256...",
 "voids": [{"kind": "standing_policy", "id": "pol_ab12cd", "label": "..."}, {"kind": "approval", "id": "...", "label": "..."}],
 "reauthorization_required": [{"kind": "standing_policy", "id": "pol_ab12cd", "suggested": {...a create body for the new binding...}}],
 "consent": {"carry_over_required": true, "records": 3},
 "queued": [{"kind": "followup", "id": "...", "consequence": "not sent through either connection; the workflow plans it again"}],
 "metered": true, "needs_paid_authorization": true, "paid_authorization_form": {...ui-schema: cost_cap_minor, currency, expires_at...},
 "setup": {"state": "setup_needed", "needed": [...]}, "warnings": ["setup_needed"]}
```

Rules:

* **Mode-neutral.** Any role-eligible binding may be chosen; no mode is preselected, ordered first or described as better. `managed` is not special-cased anywhere except the cost rule below.
* **A switch voids and asks again.** On confirm, the old connection's standing policies and terms grants are revoked (reason "connection switched"), its unspent per-action approvals are revoked, queued work for the old connection is superseded, and the response lists `reauthorization_required` with a prefilled create body for the new connection. **Nothing follows the person to the new connection**: no policy, no approval, no consent (until a person records `carry-over`, which still does not carry a policy).
* **No automatic fallback to paid connectivity.** A switch is always a person's explicit action, never a consequence of an outage. If the target connection is **metered** (managed mode, a managed holder or a cost model), `needs_paid_authorization` is true and the switch needs a `paid_authorization` (`{cost_cap_minor, currency, expires_at}`, or an existing `{authorization_id}` naming exactly this pair), otherwise `422 paid_connectivity_not_authorized`. This applies when a connection is being replaced; choosing the first connection for an empty role is not a fallback from anything, and the preview still shows `metered` and the terms. A target that is not ready is allowed (with the warning `setup_needed`, and sends will be refused until it is) because a person may switch before finishing setup; the switch never chooses another connection on its own and never falls back to the old one.
* `preview_digest` binds the confirmation to what was shown; if the state changed meanwhile the switch is `409 stale_preview` with the new preview.

### 8.3 Paid connectivity authorizations (`aos.paid-connectivity-authorization/v1`)

`{authorization_id, from_binding_id, to_binding_id, cost_cap_minor, spent_minor, currency, expires_at, authorized_by, state: active|expired|revoked}`.

| Route | |
|---|---|
| `GET /paid-authorization-schema` | the form (`aos.ui-schema/v1`): `cost_cap_minor`, `currency`, `expires_at` |
| `GET /paid-authorizations` | list with usage |
| `POST /paid-authorizations` | `{from_binding_id, to_binding_id, cost_cap_minor, currency, expires_at}`; the cap is spent atomically per use |
| `POST /paid-authorizations/{id}/revoke` | permanent |

### 8.4 Onboarding status

The per-provider onboarding view is `GET /providers` (what an account needs: scopes, provider approvals, sandbox) joined with `GET /bindings` (`setup.needed` per connection). It reports only what is recorded: a check that ran against a fixture or simulator is labelled as such and is never shown as proof for a real account.

## 9. Backends: what a workflow provides

`ui_api.IntegrationBackend` (a plain object, duck-typed; `W1Service` provides one). A workflow service supplies:

| Member | Purpose |
|---|---|
| `tenant` | the tenant of every call |
| `bindings`, `standing`, `store` (the `StandingStore`), `approvals`, `boundary`, `outbox`, `consent`, `status` (a `ProviderStatusService`), `secrets` (optional, with `put`) | the stores the contract reads and acts on |
| `roles()` | the descriptors' `roles` (`id`, `label`, `capabilities`, `providers`); `route(role)`, `set_route(role, binding_id, actor)`, `route_history(role) -> [{binding_id, actor, at}]` |
| `idempotency_path` | optional: a file for the 24-hour idempotency record (in memory without it) |
| `timelines` | `{kind: provider}` with `label`, `subject_label`, `subjects(q) -> [{id, label, state, state_label, updated_at}]` and `events(id) -> {subject, events} | None` |
| `queued_for(role, binding_id)`, `on_switched(role, from, to)` | optional: what is queued for the old connection (shown in the preview), and a hook after a switch |
| `capability_descriptors()` | optional: the descriptors' `capabilities` (default: the outbound registry) |

A workflow chooses the standing authority it runs under from the permissions a person has given that are on now (`W1Service.sync_authorizations` before each pass): a permission taken back, paused or ended returns that kind of step to asking, and nothing is set by hand in the service's configuration.

Adding W2, W3 or W4 means: register their capabilities and roles, give their approval source a `typed` card where the effect is an external communication, register context-key schemas (`ui_contract.CONTEXT_SCHEMAS`), register a timeline provider, and return their `roles()`. No route and no screen changes.

## 10. Accessibility and plain language (requirements for every screen)

* WCAG 2.2 AA; the repository's axe check runs on every screen in each state (empty, loading, error, populated, dialog open, 400 px) with no violations.
* Layout holds at **400 px** wide with no horizontal page scroll: tables become stacked cards, dialogs become full-width sheets, the kill switch stays visible.
* Everything is reachable and operable by keyboard in a logical order; dialogs trap focus, return it to the opener and close on Escape; a destructive or consequential control (Revoke, Switch, Release, kill switch) is never the default focus and names what it does ("Stop everything", not "OK").
* State is never colour alone: a chip has its word. Status changes (a receipt reconciled, a policy revoked) are announced in a polite live region; an error is announced assertively and linked to its field (`aria-describedby`, `aria-invalid`). Required fields are marked in text and programmatically.
* Forms built from schemas: every control has a visible label; help text is associated; units are part of the label; a repeatable group has Add and Remove buttons that name the item; validation runs on blur and on submit, and the first error receives focus.
* Money, dates and durations are formatted for the person's locale; a masked recipient is read as given ("a, three stars, example dot com" is not attempted: the text is what it is).
* Plain words, the app's tone: "what Sidekick is allowed to do on its own", "stop everything now", "it was sent, but we could not confirm it". No `binding`, `fingerprint`, `idempotency`, `effect` or `tenant` in visible copy; stable ids appear only inside a folded "Technical details" element.
* Honest states: a feature that is off says "not available in this installation"; an empty list says what would make something appear; nothing is pre-filled with example data; a failed load says so with a Retry.

## 11. What is not here

* The generic routes do not run against a real provider; the simulated ones in the tests are the only ones exercised.
* Per-user permissions and tenant resolution (Enterprise).
* A push channel (polling only); a bulk editor for policies; editing a policy in place (revision only).
* Credentials are held by the installation's file-backed stand-in for a credential broker (`secrets.json`, mode 0600); a broker replaces it without changing this contract.

## 12. W4 (appointments) on this contract

W4 added **no route and no screen** of its own to this contract: a role `calendar` (providers `google_calendar`, `microsoft_graph_calendar`), three capabilities (`calendar.event.create`, `.reschedule`, `.cancel`: `effect: booking`, `standing_authority: terms_grant`, `card: generic`), an `appointment` timeline provider, approval cards worded by its approval source (the typed external-communication card for an appointment message, with the time on both clocks as extra rows and an `appointment` object beside the typed fields; the generic rows for a booking, a move and a cancellation), and the existing receipts, permissions, connections and applications screens. Gaps recorded rather than worked around: no typed card for a booking, no appointment section in the typed message card, no screen for an appointment's own actions (the person's routes under `/api/integrations/w4/` stand in). See [W4.md](W4.md) section 9.
