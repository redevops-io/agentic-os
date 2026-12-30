# User context, local documents and model endpoints: the installed app's API

Everything here is served only to the person at the installed app: every route needs the local gate's session, and every change needs the CSRF header and is
registered `human_only`. A connected agent has none of these routes. JSON in and out. Errors are `{"detail": {"error": "<code>", "detail": "<words for a person>"}}`
with HTTP 422 (refused input), 409 (stale edit, unusable store, stale proposal) or 404.

`GET /api/desktop` lists what this installation offers: `{approvals, agents, applications, context}`. Show the screens below only when `context` is true.

## Context entries

An entry: `{id, kind, level, ref, key, value, text, enabled, source, created, updated, version}`.
`kind` is `preference | rule | convention | objective | term | note`. `level` is `global | app | workflow`; `ref` is the application id (level `app`), the capability
id (level `workflow`), or "" (global). `source` is `user | imported | agent`. A term is `key` = their word, `value` = its meaning. A note is `text`.

| Route | Purpose |
|---|---|
| `GET /api/context/state` | `{state: empty|ok|corrupt|newer_version|unreadable, detail, revision, entries, by_kind, limit, location, storage_note, conflicts}` |
| `GET /api/context/declarations` | what can be customised: `{capabilities: [{capability_id, title, summary, terms, keys: [{key, role, type, description, scopes, default, choices, minimum, maximum, restrictive, effect}]}], applications: [{id, name, collections: [{name, fields: [{name, type, required, choices}]}]}], kinds, scopes}` |
| `GET /api/context/entries?kind=&level=&ref=` | `{state, entries, conflicts: [{kind, level, ref, key, entry_ids}]}` |
| `POST /api/context/entries` | create; body `{kind, level?, ref?, key?, value?, text?, enabled?}`; returns `{entry, declared_by: [capability ids], conflicts, warning?}`; `warning` means no workflow uses the key |
| `PUT /api/context/entries/{id}` | edit; body is a partial entry plus `version` (the one being edited; a mismatch is 409 `stale`) |
| `POST /api/context/entries/{id}/enabled` | `{enabled: bool}` |
| `DELETE /api/context/entries/{id}` | `{deleted: bool}` |
| `GET /api/context/applied?capability=&app_id=&workflow=` | what would apply to that workflow now, and why: `{values, sources, applied, skipped: [{entry_id, reason, detail?}], conflicts, discrepancies, terms, objectives}` |
| `GET /api/context/export` | a pack `{schema: "aos.context-pack/v1", count, digest, entries}` to save as a file |
| `POST /api/context/import/review` | `{pack}` -> `{count, new, conflicts, already_here, refused, entries: [{index, status: new|conflicts|already_here|refused, code?, message?, kind, scope, key, value, text}]}`; writes nothing |
| `POST /api/context/import/apply` | `{pack, indexes?}` -> `{added, ids, enabled: false, message}`: imported entries arrive SWITCHED OFF |
| `GET /api/context/locations`, `POST /api/context/locations {path,label}`, `POST /api/context/locations/forget {path}` | remembered folder places (a hint only; registering one again uses `/api/sources/propose` then `/api/sources/confirm`) |
| `POST /api/context/remove-all` | `{confirm: "remove all my context"}` -> `{removed: n}` |
| `POST /api/context/recover` | after the person chose to start again from an unusable file |

Reasons in `skipped`: `unknown_key`, `contradicted_by_evidence`, `fact_not_settable`, `wrong_kind`, `scope_not_supported`, `invalid_value`, `overridden`.
Codes of a refused entry: `bad_kind`, `bad_scope`, `bad_key`, `bad_value`, `too_large`, `too_deep`, `too_many`, `reserved_key`, `secret_detected`, `bad_rule`, `stale`,
`store_unavailable`, `not_found`. `reserved_key` means context cannot change approvals, permissions, policy, egress or credentials.

## Follow-up workflow (the first workflow that honours context)

A rule is a `convention` entry with `key: "followup.rules"` and
`value: {id, title?, when: {app, collection, field, equals}, then: [{app, collection, values: {field: "text with {placeholders}"}}]}` (1 to 5 steps).
Placeholders: any field of the source record, and `{owner} {due} {terms} {prefix} {today}` from the person's preferences.

| Route | Purpose |
|---|---|
| `POST /api/workflows/followup/propose` | body `{record_id?}` -> `{proposals: [{proposal_id, digest, rule_id, rule_title, source: {app, collection, record_id, amount, summary}, skipped: null | {reason, why}, steps: [{step_id, app, collection, values, record_id, status: proposed|already_applied|blocked, problems, needs_acknowledgement, why}]}], context: {applied: [{entry_id, key, value, level, ref, effect, used_for}], skipped, conflicts, discrepancies, order, reason}, notes, today}`; writes nothing |
| `POST /api/workflows/followup/apply` | `{proposal_id, digest, approve: [step ids], acknowledge: [step ids]}` -> `{status, results: [{step_id, result: applied|already_applied|not_requested|needs_acknowledgement|blocked|refused}]}`; 409 `stale` when the proposal changed; a step with `needs_acknowledgement` is applied only if it is also in `acknowledge` |

## Sidekick replies (`POST /api/sidekick`) now may carry

`followups` (the propose response) and `context` for a follow-up question; `citations: [{n, source, source_id, locator, passage}]`, `grounded`, `extractive` for an
answer from the person's documents (`topic: "Your documents"`).

## Which sources a connected agent may read

Human-only (the person's own local session and the CSRF header; an agent's token is refused). A registered source is readable by an agent only if the person
authorized it for THAT agent, in the session that registered it: none by default, even for an agent that holds `knowledge.read`. The authorization lives on the
registration and ends with it (removal, sign-out, expiry, restart), and with the agent (disconnect, or any change of its grants). Nothing is persisted; source ids
are session-scoped.

| Route | Purpose |
|---|---|
| `GET /api/local-agents/{agent_id}/sources` | `{sources: [{source_id, name, kind, allowed}]}`: this session's registrations, with whether the agent may read each now; 404 for an unknown or disconnected agent |
| `PUT /api/local-agents/{agent_id}/sources` | body `{source_ids: [...]}` replaces the set (an empty list withdraws all) and returns the same listing; 422 if any id is not a live registration of THIS session (nothing changes); 503 `audit_unavailable` if a grant could not be recorded; each change appends `agent_authorize` or `agent_withdraw` (agent id, source id and folder, never document text) to the hash-chained source log |

For the agent: `knowledge.search` returns `output: []` with `note: "no source is authorized for this agent; ..."` when nothing is authorized, and `sources.search`
lists only the authorized sources.

## Model endpoints

Nothing is sent to any model unless the person authorizes that endpoint for named kinds of their own content.

| Route | Purpose |
|---|---|
| `GET /api/model-egress` | `{state, endpoints: [{id, url, model, boundary: inside|outside, categories, key_env, key_stored, note, authorized_at, roles, selected, key: none_needed|readable|inaccessible|missing, usable, problem, problem_words, serves_questions, in_use}], serving, selected, answering, selected_problem: null|key_inaccessible|key_missing|needs_consent, selected_words, selected_remedy, environment: [{name, url, state}], categories: {question|context|knowledge|app_state: words}, roles: {sidekick|apps|planner: words}, note, local_only, credentials: {available, store, words}}`; `credentials.available` is true where a key can be entered and kept (the encrypted credential store of a desktop build, once its launcher has handed over the store's key; `false` where the launcher does not); `store` names where that key is (`macos-keychain`, `windows-credential-manager`, `secret-service`, `key-file`) and `words` says it for the screen; a key is never returned, only `key_stored`. `serving` and `selected` are the endpoint chosen for Sidekick's questions (configuration, not a probe); `answering` is that endpoint only when its key can be used now (`key` is `readable` or `none_needed`) and it needs no consent; `serves_questions` and `in_use` are true only for it. `inaccessible` (the credential store is closed: locked, cancelled, denied) is never reported as `missing` (the open store does not hold the key, or the named variable is not set), nor the reverse. `selected_words` is one sentence a screen may show as it is (for `key_inaccessible` it ends with `selected_remedy`) |
| `POST /api/model-egress` | `{url, categories: [...], model?, allow_external?: bool, key_env?, key?, keep_key?: bool, forget_key?: bool, roles?: [sidekick|apps|planner], note?}` (a role needs its categories: `apps` needs `app_state`, `bad_roles` otherwise); `boundary` is CHECKED by the server; `outside` is refused (`external_not_allowed`) unless `allow_external` is true; `key_env` is the NAME of an environment variable, never a key; `key` is a key to keep in the credential store (`credentials_unavailable` 409 where none is open; `https_required` for plain http outside this computer and its private network); re-authorizing the same address and model keeps the key already kept for it (the same id, so the same credential item; the key is not read, so this works with the credential store closed) unless a new `key`, a `key_env` or `key_from_env` replaces it, or `forget_key: true` removes it; `keep_key: true` is accepted and means the same as the default. `key_from_env` is the NAME of the key variable of an address configured through the environment (`environment[].key_env`, for that address only, `bad_key_env` otherwise): the app reads that key where it is and keeps it in the store, and the answer's `moved_from_env.words` says the variable may now be removed (the app never changes environment variables). A key that cannot be written (an antivirus scan holding the new file after a few seconds of retries, a full disk) is 503 `key_not_kept` with words, and the settings file the same way is 503 `settings_not_saved`; nothing is authorized; Authorize again retries. A settings lock that stays held is 409 `store_busy` (also for a revoke). `key_from_env` names only the variable the address's own readers would send (none when that variable holds a keyless placeholder such as `EMPTY`). Saving tests the endpoint first (`GET /v1/models`, and a one-line prompt when a role that answers or plans is named) and returns the result as `check: {ok, words, models, chat}`; a failing endpoint is refused with 422 `{error: test_failed, detail: words, check}` unless `save_anyway: true` |
| `POST /api/model-egress/{id}/test` | one minimal real request (a fixed one-line prompt, none of the person's content): `{test: {ok, words, status, ms}, ...the GET view}`; `words` says in plain words what happened |
| `GET /api/model-egress/local` | model servers on this computer (loopback ports 11434 Ollama, 1234 LM Studio, 8080 llama.cpp / LocalAI, 8000 vLLM / mlx / SGLang, 1337 Jan, 5000 text-generation-webui / KoboldCpp; `GET /v1/models`, no key, no proxy, no redirect; found only when the answer is a model list with at least one model): `{found: [{server, url, models, authorized}], checked: [{server, url, answered}]}` |
| `POST /api/model-egress/models` | `{url, key?, allow_external?}` or `{id}`: the models an address serves (`GET /v1/models`), to pick one: `{ok, models, words}`. The key is used for this one request and kept nowhere; `id` uses the key kept for that authorized endpoint; a key goes in clear only to this computer or its private network (`https_required`); an outside address is asked only with `allow_external: true` (`external_not_allowed` otherwise) |
| `DELETE /api/model-egress/{id}` | revoke; takes effect on the next question; a key kept for it is deleted |
