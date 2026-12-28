# Decision correlation

`agentic_os.mission.decision_correlation` joins a selector decision to what happened after it. It records, for one
decision made by Context Runtime's online selector, the execution and verification references that followed and the
outcome that was observed, so an evaluation can later ask "what became of this decision?".

It is **off by default** and it **does not learn**. Recording an outcome never updates the selector, never changes a
choice and never enables adaptive learning.

## How the decision id travels

Context Runtime (v0.7.3, `context_runtime.optimizer.decision_log`) writes one decision record per selection when the
optimizer is given a decision log, and puts the record's random id in the plan:

```python
from agentic_os.mission import decision_correlation as dc

hub = dc.DecisionCorrelation.from_env()           # None unless the deployment opted in
scope = hub.scope("demo-accounting") if hub else None
optimizer = BanditOptimizer(estimator, decision_log=scope.decision_log() if scope else None)
plan = optimizer.select(scored, goal, context=intent_bucket)
decision_id = dc.decision_id_from_plan(plan)      # plan.extra["bandit"]["decision_id"], or None
```

The id is then carried by the contracts that already exist. Nothing in them changes:

| Existing contract | Where the id goes |
|---|---|
| Context Runtime `cr.decision-log/1` decision and outcome records | `decision_id` (written by Context Runtime's `DecisionLog`) |
| `DecisionEpisode` (`decision-episode/v1`) | `metadata["cr.decision_id"]`, via `dc.with_decision_id(episode, decision_id)`. The episode's own `decision_id` field keeps naming the decision request it was built from. |
| `ActionReceipt`, mission Action Receipt, verification result, approval | a link in the store: `scope.link(decision_id, "action_receipt", receipt_id)` (kinds `episode`, `action_receipt`, `mission`, `verification`, `approval`). The receipt is not modified. |
| Provider ids: invoice, payout, idempotency key, other external id | a link stored as a salted digest: `scope.link(decision_id, "invoice_ref", invoice_ref)`. `scope.lookup("invoice_ref", invoice_ref)` finds the decision when a reconciliation reports on that invoice. |

The outcome is recorded with `scope.record_outcome(decision_id, status, source=...)`, as a Context Runtime outcome
record. The status is one of Context Runtime's: `PENDING`, `UNVERIFIED`, `VERIFIED_SUCCESS`, `VERIFIED_FAILURE`,
`CENSORED`. Helpers map the existing results onto them:

| Existing result | Status |
|---|---|
| `OracleVerdict.VERIFIED_SUCCESS` / `VERIFIED_FAILURE` | `VERIFIED_SUCCESS` / `VERIFIED_FAILURE` |
| `OracleVerdict.CORRECT_HOLD` | `VERIFIED_SUCCESS`, abstained, no reward |
| `OracleVerdict.UNRESOLVED` | `PENDING` before the evaluation cutoff, `CENSORED` (`unresolved_at_cutoff`) after it |
| `OracleVerdict.UNSUPPORTED` | `CENSORED` (`unsupported`) |
| `VerificationStatus.VERIFIED` / `REFUTED` | `VERIFIED_SUCCESS` / `VERIFIED_FAILURE` |
| `VerificationStatus.ABSTAINED` | `UNVERIFIED` (`verification_abstained`) |
| `VerificationStatus.UNKNOWN` / `NOT_APPLICABLE` | `PENDING` |
| `ActionReceipt` `SUCCEEDED` / `FAILED` | `UNVERIFIED` (the executor's own report is not a verification) |
| `ActionReceipt` `HELD` | `PENDING` |

A `VERIFIED_*` status is accepted only from a provider fact or an independent verifier (`OutcomeSource.PROVIDER_FACT`,
`OutcomeSource.INDEPENDENT_VERIFIER`). The executor's report and anything an agent wrote are at most `UNVERIFIED`.

## What is recorded

Digests and references only:

- the decision record Context Runtime writes: the decision id, a sha256 of the selection context salted with the
  store's own salt, plan keys (`method[:strategy]:tier`), the served arm, its probability and basis, the optimizer's
  parameters digest, and the eligible arms' prior and running mean;
- outcome records: status, an optional numeric reward, whether the decision abstained, and a short reason code
  (`[a-z0-9_.:-]`, never free text);
- links: internal ids minted by agentic-os as given, provider ids as salted digests.

Never recorded: goal or prompt text, retrieved content, the raw selection context, documents, customer records,
provider payloads, credentials. The goal text passed to the optimizer is not stored.

## Opt-in

Nothing is recorded unless a deployment sets both:

```bash
export AGENTIC_OS_DECISION_CORRELATION_DIR=/var/lib/agentic-os/decision-correlation
export AGENTIC_OS_DECISION_CORRELATION_ENV=s1-demo
```

`DecisionCorrelation.from_env()` returns `None` otherwise, and `BanditOptimizer(decision_log=None)` logs nothing.
Constructing `DecisionCorrelation(root, environment)` directly is the same opt-in. Context Runtime's
`Runtime(learning=True)` does not turn it on, and turning it on does not turn learning on.

## Isolation

- One store per environment and tenant, at `<root>/<environment>/<tenant>/`, created private (directory `0700`, files
  `0600`). Tenant and environment names are lower-case labels (`[a-z0-9][a-z0-9_-]*`, at most 63 characters), so a name
  cannot point outside the root.
- A `DecisionCorrelation` serves one environment. `hub.scope(tenant)` returns a `TenantScope` that opens only that
  tenant's directory. There is no call that takes two tenants, lists tenants, or reads across stores.
- A scope refuses a record stamped with another tenant, and refuses an outcome or a link for a decision id that is not
  in its own store (`UnknownDecision`, nothing written). So a tenant that learns another tenant's decision id can
  neither read it, join to it, write an outcome against it nor delete it.
- Each store has its own random salt (in its `manifest.json`). The same selection context or the same invoice number
  produces different digests in two tenants, so digests cannot be matched across stores.
- A manifest whose tenant or environment does not match the directory it was opened for is refused.

`tests/test_decision_correlation.py` proves each of these.

## Retention

- **30 days by default.** Records older than the retention are removed on every write and by
  `scope.purge_expired()`. An expired decision takes its outcomes, its links and its rows in the derived files with it.
- **Extension up to 90 days**, only with an authorization: `RetentionPolicy(60, RetentionAuthorization(authorized_by,
  authorized_at, reason))` and `scope.set_retention(policy)`. All three fields are required; `authorized_at` is an
  ISO-8601 time; use a role or ticket reference for `authorized_by`. The authorization is stored in the store's
  manifest, and every change is appended to `retention_history` (from, to, when).
- **More than 90 days is refused** (`RetentionRefused`), with or without authorization. A refused change leaves the
  policy as it was.
- A shorter retention needs no authorization and removes what is now too old at once.

## Deletion

- **By decision:** `scope.delete_decision(decision_id)` removes the decision record and its outcomes, its links (the
  lookup index), and rewrites `derived/joined.jsonl` and `derived/metrics.json` without it, if they exist.
- **By tenant:** `hub.delete_tenant(tenant)` removes the tenant's whole store in that environment: records, links,
  derived files, manifest and salt. A store opened again for the same tenant starts empty with a new salt.
- Both return a `DeletionReport` with counts and, for a decision, the internal references that were linked to it
  (episode, receipt, mission ids), so a caller can delete copies it keeps elsewhere, such as episodes in a benchmark run.
  The hook deletes what it stores; it does not reach into other systems.

## Provider data use

An outcome derived from a provider's data (`provider="..."`) is recorded only if a purpose check allows it. The check
is any callable taking a `PurposeRequest` (tenant, environment, provider, purpose, retention class; `subject` is
`provider:<name>`) and returning `PurposeDecision(allowed, reason)`. Purposes are kept apart:
`operational_verification`, `audit_retention`, `quality_evaluation`, `offline_selector_research` (the default for
outcome collection), `adaptive_policy_update`, `model_training`.

- The default check, `deny_provider_outcomes`, denies every provider: no provider's policy is known to it.
- A denied outcome is still recorded, as `CENSORED` with reason `data_use_denied` (and the check's reason code when it
  gave one) and **no value**: the reward is dropped. The decision stays visible as censored rather than missing.
- A check that raises or returns something other than a `PurposeDecision` denies.

The data-use engine of pull request #1118 plugs in through this interface without a change here:

```python
def gate_purpose_check(gate):
    def check(req):
        decision = gate.check_learning(req.subject, kind="adaptive", scope=req.tenant_id,
                                       retention_class=req.retention_class)
        return dc.PurposeDecision(bool(decision.allowed), "data_use_gate")
    return check

hub = dc.DecisionCorrelation(root, "s1-demo", purpose_check=gate_purpose_check(data_use_gate))
```

`kind="adaptive"` is that engine's strictest learning check; map its result's fields to `allowed` as its API defines
them. Until a provider's policy for a purpose is known and recorded there, its outcomes stay censored.

## Limits

- One writer per store: run one process per (environment, tenant) store or serialise writers.
- Context Runtime 0.7.3 or later is needed (Python 3.12+), the `projects` extra installs it.
- The store is a local directory. Back it with storage that is itself isolated per environment; deleting the
  directory is what deletion relies on, so do not back it up into a place deletion does not reach.
