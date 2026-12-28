# Mission learning: which outcome signals may change planning

This note reviews every path in the public runtime by which an execution outcome can change planning weights, capability
confidence, preferences or selection policies. It records what each path is fed by, what it influences, whether it is
on by default, and what changed.

## Signal classes

Three different things can look like "success". Only the first is produced on every run.

| Class | Meaning | Where it comes from in the runtime |
|---|---|---|
| Executor reliability (operational health) | the operator call returned without error | `NodeSucceeded` / `NodeFailed`. A node counts as failed when it raised, returned a staged result without approval, reported its own failure, or a verifier rejected its result. A node counts as succeeded when it completed, and on many nodes no verifier runs. |
| Verified correctness | an independent check accepted the result | the P7B verifier (`record_verification`), only for nodes that need verification |
| Owner utility | the outcome was worth something to the owner | business-value metadata, recorded outcome events with rewards, owner-run experiment verdicts |

Executor-reported success is circular as a planning input. A capability that returns quickly and wrongly looks
"reliable". A capability that was approved by a human and then completed looks "proven", so the next run asks the human less.

## What changed

`LearningRouter` (`agentic_os/mission/learning.py`) now takes `adaptive_confidence: bool | None = None`.

- **Default: off.** When the argument is not passed, the env flag `AGENTIC_OS_MISSION_ADAPTIVE_CONFIDENCE` decides.
  `1`, `true`, `yes` or `on` turn it on; unset or any other value means off.
- **Off (default):**
  - `record_capability` still records the executor-reported outcome, so `policy()`, `capability_confidence()`, the `/learning` endpoint and EXPLAIN still show it.
  - `CapabilitySpec.confidence` keeps its declared value.
  - `planning_confidence()` returns `None`.
- **On (research configuration):** the previous behaviour.
  - The rolling rate is written into `CapabilitySpec.confidence`.
  - `planning_confidence()` returns it.
- **Policy plane change:** `PolicyDecisionPlane` reads the learned rate through `planning_confidence()`. A caller-supplied learner object that only has `capability_confidence()` keeps the older reader, because passing one is an explicit configuration.

No new learning mechanism was added, and no production learning policy is enabled by this change.

## Path inventory

### LearningRouter (`agentic_os/mission/learning.py`)

`MissionRuntime` creates one by default (`self.learning = learning or LearningRouter(registry)`). All its state is
in memory for the life of the process. None of it is written to disk.

| # | Path | Signal | Influences | Before | Now |
|---|---|---|---|---|---|
| L1 | `record_capability` → `_cap_stats` | executor-reported (a verifier REJECT also counts as a failure) | `policy()["capability"]`, `capability_confidence()`, `/learning`, cockpit panel | on | on (observability) |
| L2 | `record_capability` → `CapabilitySpec.confidence` write-back | same as L1 | see "Readers of `CapabilitySpec.confidence`" | **on** | **off unless opted in** |
| L3 | `capability_confidence()` → `PolicyDecisionPlane.assess` | same as L1 | the `uncertainty` and `novelty` terms of the dynamic-risk score, and so whether a human gate fires | **on** | **off unless opted in** (`planning_confidence()`) |
| L4 | `record_verification` → `_verify_stats` | verifier accept/reject (verified correctness) | `policy()["verification"]` only | on | unchanged |
| L5 | `record(MissionOutcomeEvent)` → `_plan_stats` | executor-reported mission success | `policy()["planning"]`. `plan_success()` has no reader. | on | unchanged |
| L6 | `record(...)` → `_business` | business-value metadata on mission success (owner utility, gated on executor-reported success) | `business_value()`, read by the demo script only | on | unchanged |
| L7 | `retrieval_hook` | mission outcome | whatever the caller installs | off (`None`) | unchanged |
| L8 | `attach(store)` (bus replica) | the same events as L1, L5 and L6 | a separate router. Only its write-back (L2) could reach planning, and that is now behind the same flag. | not wired by default | unchanged |
| L9 | `reflect()` → `ReflectionEmitted` | trace scan | the event and the UI only. `better_capability` has no planning reader. | on | unchanged |

### Readers of `CapabilitySpec.confidence`

These readers are unchanged. With the default, they now always see the declared value.

- `mission/cost.py` `capability_score` / `rank_candidates`. This ranking:
  - chooses the default binding in `LocalContextRuntime` (`mission/context.py`);
  - orders the alternative providers that `ActivePlanner` tries (`mission/plan_select.py`).
- `mission/simulator.py` `simulate`. It computes `expected_success` and adds the "low-confidence side effect" notes. Its projection is the score `ActivePlanner` uses to choose between candidate plans.
- `mission/policy_decision.py` `assess`. It uses `min(cap.confidence, learned, beliefs)` as the uncertainty term.
- `MissionRuntime._node_decisions` (EXPLAIN) uses it for display and for sorting alternatives.

### Other mechanisms that learn from outcomes

| Mechanism | On by default | Signal | Influences | Persisted | Action |
|---|---|---|---|---|---|
| P9b `LearningStack` (`mission/learners.py`): routing, model selection, plan policy | observes: yes | executor-reported node and mission success | nothing until `MissionRuntime.promote_recommendation(...)`, an explicit, audited governance call that `_apply_promoted_choice` then honours. `model_selection` has no reader. | in memory, plus a `RecommendationPromoted` event | unchanged (already shadow-only) |
| `outcome_learning.UtilityModel` + `policy_promotion` | no: the `static-0` policy | recorded outcome events (observed reward, attribution confidence), i.e. owner utility | `select_action` in Projects priorities, but only through the registry's PROMOTED policy, after a held-out gate and `apply=True` | policy registry file | unchanged |
| `priority_engine.record_outcome` | n/a | builds an `OutcomeEvent` | nothing by itself (a pure function) | no | unchanged |
| `overlays` reward sink | yes, as `LocalRewardLog` | outcome records | append-only. No learner in the public default. | log | unchanged |
| `commercial.learning.learn` | when called | commercial outcomes onto the reward sink | the same as the reward sink | log | unchanged |
| Merge advisor (`mission/merge.py`), topology optimizer (`mission/topology.py`) | no: none / deterministic rules | an overlay would choose | an overlay would choose | n/a | unchanged |
| `DecisionIntelligence` (`integrations/business`) | no: `NoLearningDecisionIntelligence` | verified outcomes, if an implementation is registered | advisory proposals only | n/a | unchanged |
| `projects/workflow_learning` | proposals only | experiences, then Wilson-bounded patterns | new workflow versions, only after governed review | yes, as candidates | unchanged |
| `market/strategy_memory` | when used | verdicts from the owner's own experiments (verified, owner utility) | `prioritize()` ordering of strategy candidates | in memory | unchanged: the signal is not executor health |
| `mission/target_selection`, `mission/provider_benchmark` | yes | versioned statistics snapshots and premise-witnessed benchmark results | target choice over a fixed snapshot | snapshots | unchanged: deterministic per snapshot |
| `mission/trust.py` | yes | the owner's trusted-sources file | which capability sources can be bound | file | unchanged: not outcome-driven |

## Why the default changed

Before this change, three things followed from the default write-back:

- **Planning varied across runs of the same mission.** One failed run of a provider set its confidence to 0.0, and the next run bound a different provider. Whether that is right depends on whether the failure was the provider's fault, which executor reports cannot tell.
- **Executor success removed human gates.** Take an irreversible, side-effecting capability with a low declared confidence. Under the dynamic-risk rule it was gated. After one approved, completed run its confidence became 1.0, the uncertainty and novelty terms fell to 0, and later runs were not gated. `tests/test_mission_learning_default_off.py` pins both directions:
  - the default keeps the gate and keeps the same risk factors every time;
  - the opt-in lowers the score.
- **The effect crossed missions.** `CapabilitySpec` objects are shared by every mission's policy-scoped view of the registry. So one mission's outcomes changed binding and gating for every later mission in the process.

## Compatibility

- **Ordinary execution.** Missions plan, run, fail and compensate as before.
- **Unchanged without the flag:** binding, plan selection, simulation and the risk score now use declared metadata only.
- **Research configurations still work:** pass `LearningRouter(registry, adaptive_confidence=True)` to `MissionRuntime(learning=...)`, or set `AGENTIC_OS_MISSION_ADAPTIVE_CONFIDENCE=1` for the default router. `tests/test_learning.py::test_capability_learning_shifts_provider_after_failure` runs that configuration.
- **One test changed:** `tests/test_compensation_review_fixes.py::test_k5_cancelling_a_mission_that_holds_an_effect_records_it` depended on the first mission's approved run lifting the second mission's gate.
  - Under the old default, the second mission ran `port.close` without a gate and parked at `report.submit`.
  - Now it parks at `port.close`, as the first mission did, so later steps have no status yet.
  - The test now tolerates steps without a status. It still checks that cancelling records the held lock as a retained effect.
