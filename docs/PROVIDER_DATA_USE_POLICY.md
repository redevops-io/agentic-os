# Provider data-use policy (operator guide)

A connector that can read a provider's data is not thereby allowed to do anything with it. `connector_capabilities.yaml` says what an adapter can do; `agentic_os/integrations/business/provider_data_use.yaml` says what the provider's **terms** let us do with the result, and the runtime enforces it. Decision record: `docs/adr/ADR-provider-data-use-policy.md`. Nothing here is legal advice; every seeded entry is `UNREVIEWED`.

## Reading a policy entry

```yaml
stripe:
  legal_review: UNREVIEWED            # UNREVIEWED | REVIEWED | CLARIFIED_IN_WRITING
  last_reviewed: "2026-12-12"         # date the terms were last READ (not a legal sign-off)
  effective_date: null                # when the terms took effect, if known
  official_url: https://stripe.com/legal/ssa
  source_clause: "SSA §4.7 ..."
  data_use:
    model_training_fine_tuning: {value: PROHIBITED, clause: "SSA §4.7(e) ...", confidence: CONFIRMED}
  agent_registration: {required: "NO", status: NOT_APPLICABLE, by_channel: {mcp: {required: "YES", status: UNREGISTERED}}}
  metered_api: {mode: ACTIVE, unit_costs: [{name: ..., amount: "0.01", currency: USD, per: action}]}
  capabilities: {billing.refund.execute: {data_use: {...}}}     # may only tighten the provider block
```

Each of the eight dimensions has one value. **Quote `"YES"` and `"NO"`** (YAML reads bare `no` as false; the loader tolerates it but do not rely on that).

| Value | Meaning |
|---|---|
| `ALLOWED` | allowed, no conditions. Only valid once reviewed and with a CONFIRMED clause (written clarification from the provider for adaptive learning, training and cross-customer) |
| `RESTRICTED` | allowed only while every listed `conditions` entry is attested by the code at the enforcement point, and within `max_retention_class` for retention |
| `PROHIBITED` | denied |
| `UNKNOWN` | **denied**. Also what an unlisted dimension, provider or capability is |

`confidence`: `CONFIRMED` = read on an official provider page; `UNCONFIRMED` = second-hand, inferred or not found. UNCONFIRMED is never ALLOWED, and we do not record PROHIBITED on a clause we only heard about: it stays UNKNOWN (a denial either way) with the report in `clause`.

| Dimension | What it gates |
|---|---|
| `operational_use` | using the data for the connected customer's own purpose; required by every purpose |
| `inference_with_external_models` | sending it to a model outside the customer's boundary for inference (no learning) |
| `external_model_provider_disclosure` | the fact of disclosing it to that model provider (retention, logging, sub-processing). Needed together with the one above |
| `retention_persistent_copy` | keeping it beyond the request: `session`, `cache`, `persistent`. Nothing but `transient` is allowed unless this permits it |
| `derived_aggregated_data` | using data derived or aggregated from it anywhere beyond the transient, in-boundary, own-customer loop |
| `runtime_adaptive_learning` | the runtime adapting from outcomes with no weight change (includes customer-specific decision optimisation, which is this at single-customer scope) |
| `model_training_fine_tuning` | any use that changes model weights |
| `cross_customer_learning` | one customer's data shaping, or being visible to, another customer |

An export to a file, a dataset or a third-party system (including an external agent through the gateway) is always judged as a persistent copy, whatever retention class the caller declared: a lower declared class cannot relax it. An export to the customer's own connected system needs only operational use.

Operational telemetry (counts, latency, cost) is its own purpose and must be content-free; inference is not learning is not training.

## What the engine does

`decide(request)` (pure; `data_use.py`) is called from `DataUseGate.check_*` at the points where data leaves or persists. For each provider the data came from it looks up the dimensions the purpose needs (`MODEL_INFERENCE` to an external model: operational use, inference, disclosure; `TRAINING`: operational use, training, derived, retention; and so on) and requires each to allow. The result names the first telling denial, the clause, and lists every finding in a JSON receipt. Same inputs, same answer.

- **Labels travel with data.** `gate.tag(provider, capability, value)` at the connector, `gate.tag_mcp(server, ...)` for MCP results, `gate.derive(value, *inputs, transform=...)` for anything computed. Derived data carries every input's provider, so the strictest restriction applies. `derive()` refuses a bare input; `gate.local(...)` declares data that genuinely has no provider; `gate.synthetic(..., generator=...)` declares generated data.
- **A bare value is untagged and is denied** at every gate (`DENY_UNTAGGED`), because it may be provider data whose tag was stripped. `gate.export()` returns an envelope that carries the label; `gate.import_envelope()` refuses one without it. Writing into another connector's system (`destination_kind="customer_system"`, with an `object_ref`) records lineage, so reading that object back is tagged with the original restrictions too.
- **Synthetic data is exempt**, and the receipt says so (`synthetic_exempt`, `synthetic_note`). Mixed with real provider data, the real part still decides. Use synthetic fixtures for development, evaluation and demos wherever data-use rights are unclear; never record a customer tenant as a fixture or eval set.
- **Today's policy wins.** The label carries the policy as it was when tagged, and every gate also re-resolves the registry and takes the stricter of the two.
- Set a `seal_key` on the gate to HMAC-seal labels so an edited or forged label (for example one flipped to synthetic) is refused. Without a key the seal only catches accidents.

## Purposes

Work that learns from outcomes needs a finer split than the engine's kinds of use, because terms that permit one may be silent on another. `data_use_purposes.py` names six purposes and evaluates each separately; `gate.check_purpose(subject, purpose)` records one receipt (`data-use-purpose-decision/v1`) that nests every engine receipt it asked for.

| Purpose | What it covers | Engine questions (all must allow) | Provider-terms questions (all must be answered in writing) |
|---|---|---|---|
| `operational_verification` | checking, within the run and for the same customer, that an operation did what it was asked to | `RETAIN` transient | none |
| `audit_retention` | keeping a record of what happened beyond the run (session or longer) | `RETAIN` at the class kept | none |
| `quality_evaluation` | collecting outcomes in shadow and scoring them, with no change to behaviour | `RETAIN` (derived) and `ADAPTIVE_LEARNING` | shadow outcome collection, offline evaluation, derived-metric retention (if kept) |
| `offline_selector_research` | comparing selection policies offline on retained outcomes and metrics | `RETAIN` (derived) and `ADAPTIVE_LEARNING`, judged as persistent | shadow outcome collection, offline evaluation, derived-metric retention, derived-metric use |
| `adaptive_policy_update` | changing runtime behaviour (routing, selection, confidence) from outcomes | `ADAPTIVE_LEARNING`, judged as persistent | shadow outcome collection, derived-metric retention, derived-metric use, adaptive policy update |
| `model_training` | changing model weights | `TRAINING` and `ADAPTIVE_LEARNING`, judged as persistent | derived-metric retention, derived-metric use, model training |

A cross-customer use of any purpose also asks `CROSS_CUSTOMER_POOL`; operational verification refuses one. Where it is not settled which engine question a purpose is (is shadow logging for offline evaluation adaptive learning, or derived data?), both are asked, so the stricter reading applies until counsel answers.

Provider-terms answers live in `provider_purpose_terms.yaml`. An answer is honoured only if it is ALLOWED (or RESTRICTED with every condition attested), cites a CONFIRMED clause, and the provider's entry in `provider_data_use.yaml` is CLARIFIED_IN_WRITING; anything else, including a question or provider not in the file, is a denial. Every answer is UNKNOWN today, so the four research and learning purposes are denied for all provider data; synthetic data stays exempt. Each answer names the drafted question to the provider (see the counsel package); none has been sent.

`tests/test_data_use_purposes.py` enumerates every registered provider and capability and checks that no purpose is allowed where an engine decision it covers was denied, and that nothing outside the committed baseline (`tests/data/data_use_purpose_baseline.json`) is allowed. The engine file itself is unchanged. The governed-MCP bridge exposes the five new purposes as data uses, and holds its existing `runtime_adaptive_learning` and `model_training` uses to `adaptive_policy_update` and `model_training` as well, so they can only get stricter.

## How legal review changes what is honoured

| Recorded | UNREVIEWED | REVIEWED | CLARIFIED_IN_WRITING |
|---|---|---|---|
| `PROHIBITED`, `UNKNOWN` | denied | denied | denied |
| `RESTRICTED`, low-risk dimension (operational use, retention, derived) | honoured with its conditions | honoured | honoured |
| `RESTRICTED`, high-risk dimension (inference, disclosure, adaptive learning, training, cross-customer) | acts as UNKNOWN (denied) | honoured with its conditions | honoured |
| `ALLOWED` | not loadable | loadable except for adaptive learning, training and cross-customer | loadable |

The loader rejects a file that records ALLOWED without the review it needs, RESTRICTED without conditions, a CONFIRMED claim without the provider's `official_url`, a non-UNKNOWN value without a `clause`, or a condition that is not in the closed vocabulary (`data_use.CONDITIONS`). To relax a value: have counsel read the live terms, change the value, cite the clause, set `legal_review` and `last_reviewed`, and say in the pull request what changed. Counsel's reading of public terms is REVIEWED; the provider confirming in writing is CLARIFIED_IN_WRITING. A capability block can only tighten; to loosen one capability set `loosen: true` and give that capability its own `legal_review` of at least REVIEWED.

## Adding a provider

1. Add the provider and capabilities to `connector_capabilities.yaml` as usual. `tests/test_provider_data_use.py` now fails until the provider has an entry in `provider_data_use.yaml` (or is listed in `providers_unreviewed`, which means "known, terms not read: every use denied").
2. Read the provider's current terms and API policy. Write one dimension at a time; where you cannot read a clause or only have a secondary source, leave it UNKNOWN and put what you heard in `clause` with `confidence: UNCONFIRMED`.
3. Record `official_url`, `effective_date` (if stated), `last_reviewed` (today), `source_clause`, `agent_registration` (per channel if MCP differs) and `metered_api` with unit costs as data. Leave `legal_review: UNREVIEWED`.
4. Make the connector or bridge call `gate.tag(...)` / `gate.tag_mcp(...)` on what it returns (`gate.tag_run(mission_run)` labels every step of a governed MissionRun) and `gate.check_invoke(provider, capability, channel=...)` before calling; carry `Tagged` values (or derive them) until they reach a gate.
5. Run `pytest tests/test_provider_data_use.py`.

## Adopting it (other connectors, the MCP bridge)

`resolve_policy(provider, capability)` returns the policy for any provider/capability and never raises; an MCP tool the bridge cannot resolve to a provider + capability is all-UNKNOWN and every gate denies it. The gate surfaces: `check_invoke` (registration, metering), `check_model_egress`, `check_persist`, `check_learning(kind="adaptive"|"training"|"pooling")`, `check_purpose(subject, purpose)` (the six purposes above), `check_telemetry`, `check_export`/`export`; `DataUseEgressPolicy` wraps the agent gateway's egress policy; `ModelEgress.decide(..., data_use=DataUseCheck(gate, subject))` adds the provider check to Sidekick's endpoint authorization. In context-runtime see `docs/PROVIDER_DATA_USE.md`.

## Known limits

- A caller with code access can build a label; the optional seal key raises the bar, it is not a security boundary against that caller.
- Plain dicts that never pass through `Tagged` are untagged. Surfaces not yet adopting labels (see the ADR) are not covered.
- An untagged output from an internal app capability whose manifest names no registered provider passes the gateway export check unchanged.
- Conditions are attested by the calling code, not verified by the engine; a wrong attestation is a code defect that the receipt makes visible.
- Closed condition vocabulary additions made with the Xero declaration: `associated_user_consent` (Xero cl. 7(b)(ii): the user the data belongs to consented to it being passed on) and `provider_use_case_approved` (Xero cl. 8: the provider approved this app's use case). A copy of `CONDITIONS` in another engine (context-runtime) needs the same two names; the shared conformance vectors do not use them.
- The retention dimension is evaluated only when the request states a retention class above `transient`, and `check_export()` defaults to `transient`; an export to a third-party system must therefore pass `retention_class="persistent"` to be gated by `retention_persistent_copy`. There is no dimension for "supply API Data to another app or third party" (Xero cl. 29); the closest are `external_model_provider_disclosure` (models), `retention_persistent_copy` and `derived_aggregated_data`. Recorded, not changed here.

### Xero (declared 2026-12-12; UNREVIEWED)

Declared in `provider_data_use.yaml`: training, fine-tuning, adapting and enhancing AI Models PROHIBITED (cl. 7(b)(i)); passing API Data to a third party RESTRICTED to consent of the associated user (cl. 7(b)(ii); high-risk, so denied until counsel reviews it); operational use RESTRICTED to the Xero-approved use case (cl. 8) with writes additionally needing `human_approved`; inference, adaptive learning, derived and cross-customer use UNKNOWN (denied). Not expressible as a dimension and tracked in `docs/XERO_INTEGRATION.md`: cl. 10 (written agreement before mentioning Xero or using its brand in promotion) and cl. 29 (no bots that simulate user actions, which is why Xero's reconcile screen is never automated).
