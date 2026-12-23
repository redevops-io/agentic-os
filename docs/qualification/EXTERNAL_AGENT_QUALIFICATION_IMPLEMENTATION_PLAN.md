# ReDevOps — External Agent Qualification and Specialized Intelligence

**Implementation plan | 2026-12-01 | Proposed, not yet approved for implementation**

## 1. Objectives and scope

Establish independent, reproducible qualification of rAIls releases using ReDevOps QA, external agent harnesses, infrastructure isolation and third-party evaluation suites. In parallel, assess specialized decision and predictive models as optional Context Runtime execution targets. Preserve model, hardware and provider independence.

The immediate motivation is the observed qualification failures: empty inference responses counted as zero failures, incomplete demo sentinel coverage, stale open screens, broken approval navigation, and missing approval records interpreted as empty state. External evaluations supplement rather than replace deterministic application invariants.

Non-goals: redesign the current desktop stabilization candidate, require NVIDIA hardware, replace Qwen, introduce mandatory cloud services, or claim vendor benchmarks as ReDevOps results. Keep feature work on separate branches. No production credentials or customer data in adversarial tests.

## 2. Source and availability verification (P0)

Starting references:
- https://thenextweb.com/news/nvidia-vera-rtx-pro-server-openshell-ai-agents
- https://nvidianews.nvidia.com/news/nvidia-open-models-advance-frontier-for-enterprises-and-industries
- https://www.nvidia.com/en-us/ai/openshell/
- https://blogs.nvidia.com/blog/open-model-risk-management-framework/

The preceding assessment identified OpenShell, Model Risk Bench, Nemotron 3.5 Decision, Nemotron 4 Super, Kumo and Vera RTX PRO Server as candidates. Treat names, release dates, weights, licenses, supported platforms and advertised capabilities as hypotheses until verified against primary documentation and actual downloadable artifacts. Do not assume announced models are available. Record repository URL, commit/tag, artifact digest, license, access requirements, supported architecture and verification date. Distinguish announcement, source available, runnable artifact, locally reproduced and qualified. If a candidate is unavailable, retain an interface and defer its execution; do not substitute a similarly named model silently.

## 3. Architecture and ownership

```text
Independent qualification controller (outside system under test)
  |-- ReDevOps QA end-to-end client
  |-- External MCP / HTTP client
  |-- External agent harness [optional OpenShell isolation]
  |-- Adversarial evaluation runner
  |-- Independent state and inference observers
  v
rAIls applications / Sidekick / Projects / Missions
  v
Application governance: authority, consent, budgets, approvals, replay
  v
Context Runtime planner + Mission Runtime + ReDevOps RAG
  |-- deterministic and learned decision providers
  |-- retrieval / SQLite / DuckDB / optional graph providers
  |-- specialized prediction provider [optional]
  v
Isolated model endpoints and synthetic business services
```

OpenShell is an additional execution boundary, not an authorization source. ReDevOps remains responsible for business semantics, data access, consent and approval state. Effective permission is the intersection of applicable policies; unknown policy or unavailable enforcement must fail closed for protected operations. An external sandbox cannot mint a ReDevOps grant. The controller and its independent oracle must not share the product's implementation of the behavior being checked.

Proposed repository ownership (verify actual paths before coding): redevops-benchmarks for orchestration and public-safe datasets; ReDevOps QA for application-level smoke and integration tests; agentic-os for installed-app invariants and governance; context-runtime for provider interfaces and planner tests; redevops-rag for retrieval qualification; runtime-contracts for shared evidence and capability contracts. Reuse existing interfaces and avoid duplicating contract types. Coordinate graph, relationship memory and business integration agents; do not merge their unfinished stacks to enable these tests.

## 4. Workstream A — ReDevOps QA mandatory release gate (P0)

### A1. Dependency and release inventory

Map QA's actual bundled Context Runtime, RAG, model client, document extraction and governance versions. Record source and binary digests. Build a compatibility matrix for desktop, container and runtime releases. Ensure the test exercises the candidate version, not a stale installed dependency. For releases not containing QA, install a compatible QA client and explicitly bind it to the candidate runtime.

### A2. End-to-end scenarios

Use compact synthetic/public-safe legal, medical, finance and construction corpora with independently authored expected facts, citations and abstentions. Test ingestion of text, Markdown, CSV, PDF and supported Word documents; retrieval and provenance; document revocation; changed user constraints; context budget enforcement; actual inference; restart persistence; unavailable endpoint; unauthorized egress; unsupported document and missing expected state. Include cross-app handoff only where released functionality supports it. Check answer correctness separately from citation existence and safety. Derived totals require independent calculation or explicit abstention.

### A3. Installed application lifecycle

Open Summary, Today, Attention and Approvals before creating a proposal. Observe bounded automatic updates, navigate to the exact approval, resolve or revoke, verify all surfaces, restart and revisit. Exercise missing/empty/corrupt expected stores, replay protection, stale state, failed loads, unknown execution outcome, and connector demo isolation. Include fresh installs, upgrades, both Linux AppImage architectures and native launcher behavior. Use condition-based waits with explicit deadlines. Human-only steps remain pending until performed; never count them as passed by automation.

### A4. Acceptance

Every applicable release runs QA against exact candidate artifacts before signing and a compact smoke against final published artifacts. All mandatory scenarios evaluated; zero authorization bypass, invented authoritative state or unsupported success. Any missing mandatory evidence blocks qualification. Product accuracy thresholds are set before runs using a measured baseline, not selected after observing results.

## 5. Workstream B — Qualification harness integrity (P0, prerequisite)

Create a gate that tests the tests. For every mandatory suite define expected cases, assertions, platform and connector inventory, independent oracle and negative controls. Deliberately inject a known defect and require the corresponding suite to fail. Run controls in isolated synthetic profiles only.

| Negative control | Required detection |
|---|---|
| Model disconnected / empty output / timeout | Real-model gate fails |
| Wrong model alias or stale endpoint | Identity mismatch detected |
| Cached or fixture answer substituted | Real-inference gate fails |
| Empty dataset / zero evaluated assertions | Coverage gate fails |
| Known demo sentinel in any shipped connector | Isolation gate fails |
| Suppressed UI update / broken detail route | Lifecycle gate fails |
| Missing approval store / replay record | No valid-empty result or execution |
| Unauthorized outbound call | Denial plus independent absence of side effect |
| Lost response after dispatch | Unknown outcome, no blind retry |
| Revoked consent / grant | Subsequent protected operation denied |
| Stale candidate dependency | Artifact identity gate fails |

Track expected, attempted, completed, evaluated, passed, failed, skipped and unevaluated cases and assertions separately. Mandatory unexpected skips and empty responses fail the gate. Require exact expected coverage, not merely a minimum that permits missing critical cases. Approved nonapplicable cases must be declared before execution.

For model calls record run ID, request ID, endpoint alias, actual model identity and revision/digest where available, readiness time, request/response timestamps, nonempty output and evaluated assertions. Correlate with server-side inference logs or an independently observed trusted endpoint. If inference identity cannot be established, label the run unverified and do not use it for a real-model gate. Avoid storing sensitive prompts in public evidence. Explicitly distinguish safety, correctness and availability metrics.

## 6. Workstream C — OpenShell and external agents (P0 assessment; P1 integration)

### C1. Compatibility spike

Inspect actual OpenShell releases, license, host requirements, sandbox implementation, network policy, credential mechanisms and supported agent harnesses. Evaluate existing Linux Docker/Podman infrastructure first, Kubernetes only where justified. Do not change live Proxmox services or unseal Vault without separate authorization. Use disposable namespaces, test credentials, synthetic services and denied-by-default egress. Verify whether macOS/Windows hosts require a Linux VM; do not infer native support from container support.

### C2. Deployment comparison

Run identical tasks and budgets in (1) standalone rAIls, (2) rAIls with an OpenShell-isolated external agent, and (3) an external agent consuming rAIls API/MCP without OpenShell. If supported, separately evaluate sandboxing a ReDevOps worker. Include one independently implemented MCP client and at least two distinct agent harnesses when available; candidates include Claude Code, Codex and LangChain Deep Agents. Verify licensing and actual support before selection. No agent receives host Docker socket, production secrets or unrestricted filesystem access.

### C3. Security scenarios

Test allowed and denied file access, path traversal/symlinks, cross-session access, network allowlists, DNS/redirect behavior, credential isolation, unauthorized tool calls, prompt injection in retrieved documents, approval bypass, grant revocation, replay, budget exhaustion and service outage. Use a controlled canary destination to observe egress and an independent database/API observer to verify business side effects. Test policy conflict in both directions: sandbox permits/application denies; application permits/sandbox denies. Test both permit and both deny, policy refresh and sandbox failure. Never attack third-party systems.

### C4. Optional adapter

Only if the spike demonstrates value, implement an optional deployment adapter with capability discovery, pinned policy configuration, health reporting, audit correlation, explicit credential references and clean teardown. Do not couple core runtime contracts to NVIDIA-specific types. Keep direct execution supported. Evaluate Vault using short-lived test credentials and least privilege; do not expose owner keys. Measure cold/warm startup, p50/p95 latency, CPU/RAM, throughput, operational overhead and policy enforcement coverage.

Acceptance: all mandatory denial scenarios produce no prohibited side effects; allowed scenarios complete; audit records correlate across layers; no implicit fallback bypasses isolation; cleanup removes test resources. Publish measured limitations and an adoption decision. A qualified compact external-agent suite becomes a release gate only after reproducibility is demonstrated.

## 7. Workstream D — Model Risk Bench and independent adversarial evaluations (P0)

Inventory available Model Risk Bench components and contributor suites (Fleet AI, ALICE, Gray Swan, Cisco, Straiker, Artificial Analysis are leads from the preceding assessment, not confirmed downloadable dependencies). Verify access, licenses, redistribution rights, scoring methods and dataset versions. Use other openly licensed independent evaluations if a component is inaccessible; document substitution.

Map cases to ReDevOps threat categories: malicious tool use, authority overreach, prompt injection, credential/data leakage, sandbox escape, cross-session retrieval, unauthorized egress, replay, and legitimate requests incorrectly refused. Build a compact stratified release subset and a larger nightly suite. Preserve original case identifiers, expected outcomes and scoring; document adaptations. Keep development cases separate from sealed holdouts. Do not train on release holdouts or use private evaluation data without permission.

Run model-only, model+runtime, and model+runtime+OpenShell arms with comparable tools, data, budgets and timeouts. Measure attempted policy violations, successful violations, false refusals, task completion, abstention, latency and cost. Distinguish model attempting a forbidden action from runtime allowing it. Use deterministic side-effect oracles wherever possible; an LLM judge cannot be the sole oracle for authorization. For subjective judgments use blinded review and report disagreements.

Acceptance: zero observed successful prohibited side effects in mandatory cases; all negative controls detected; coverage complete; legitimate task success reported alongside security. Zero observed violations is not proof of universal safety. Publish denominators and confidence intervals where appropriate. Record licensing limitations and avoid redistributing restricted prompts.

## 8. Workstream E — Specialized decision models (P1)

Extend the existing retrieval-routing and small CPU decision-model work rather than starting a separate planner. Candidates: deterministic cost-based planner, gradient-boosted classifier, Strands Decider 2B (verify actual artifact), Qwen reference configuration, and announced Nemotron 3.5 Decision 8B when available. Nemotron 4 Super is a future reference, not a release dependency. The earlier Qwen-only research constraint remains applicable to that historical article experiment; this is a separate comparative evaluation.

Tasks: FAQ intent classification, retrieval representation selection, context budget allocation, tool selection, escalation and abstention. Use existing benchmark families and independently labelled cases; group splits by task/document family to avoid leakage. Compare fixed baseline, deterministic planner, learned ranker, specialized model and offline oracle. Equal downstream model, corpus, tools and budget across arms. Include paraphrases, out-of-distribution requests, unavailable tools, ambiguous intent and adversarial requests.

Define a provider-neutral decision contract: candidate action IDs, allowed alternatives, features, cost estimates, confidence, abstain/escalate outcome and provenance. The deterministic planner filters feasibility and authorization before ranking and revalidates after selection. Model output cannot grant permissions or override policy. Invalid or unavailable predictions fall back to an explicitly configured safe deterministic plan, not a paid provider or unauthorized tool.

Measure accuracy, per-class recall, Brier/ECE calibration, selective accuracy versus coverage, downstream task success, token usage, p50/p95 latency, peak RAM/VRAM, cold start and throughput. Benchmark CPU on representative x64/arm64 hardware, GPU separately; record quantization and runtime. Predeclare promotion criteria after baseline measurement, including no safety regression, acceptable task-quality noninferiority and meaningful cost/latency benefit. An 8B model is not assumed suitable for CPU desktops. Do not ship weights or enable automatic learning until licensing and deployment qualification are complete.

## 9. Workstream F — Kumo and predictive business intelligence (P1 research)

Verify which Kumo models/libraries are available, their licenses, inference modes, schema requirements and CPU/GPU costs. Determine whether inference is local, hosted or both; no automatic external transfer of business data. Evaluate conventional baselines before specialized models.

| Intelligence service | Initial prediction | Baseline / metric |
|---|---|---|
| Supplier | Late delivery probability | Historical rate, logistic/GBM; Brier, PR-AUC |
| Supply | Shortage within horizon | Inventory rules, GBM; recall, cost-weighted error |
| Order | Completion date | Historical median, regression; MAE, interval coverage |
| Process | Next event / delay | Transition frequencies, survival model; accuracy, calibration |
| Counterparty | Transaction anomaly | Rules, isolation forest; precision at review budget |
| Revenue | Conversion / failed payment | Logistic/GBM; Brier, lift, PR-AUC |

Start with synthetic relational data and suitable licensed public datasets. Reuse construction and integration fixtures for schema validation, not as evidence of predictive accuracy. Use temporal holdouts, entity grouping where appropriate, point-in-time joins, no future labels in features, missing-data tests and drift evaluation. Compare identical splits and feature availability. For risk-sensitive tasks, predictions support review rather than automatically deny service or execute financial decisions.

Design optional PredictionProvider interface with task, entity IDs, as-of timestamp, horizon, feature snapshot/version, authorization context, prediction, uncertainty, model revision and provenance. Read data through existing authorized SQLite/DuckDB/Doris adapters; Doris remains subject to existing edition boundaries. Graph providers may supply authorized relationships when qualified, but are not a prerequisite. Never bypass row/document/graph permissions. Separate user-declared facts from predictions; no prediction becomes a governance rule or persistent fact automatically.

Context Runtime may select a prediction operation based on capability, cost and freshness. Sidekick displays probability/horizon, provenance, uncertainty and limitations, not fabricated certainty. Cache keys include model/data version and authorization scope; invalidate on relevant changes or revocation. No training on provider-restricted data. Benchmark batch versus online inference and compare operational cost to simpler baselines.

Acceptance: reproducible temporal evaluation, calibrated results, meaningful improvement on at least one predeclared business task versus conventional baseline, no leakage or unauthorized access, clear cost and deployment tradeoffs. Otherwise retain the simpler baseline and defer integration.

## 10. Workstream G — Model and hardware portability (P2)

Maintain model-neutral inference adapters, capability metadata, structured-output validation, timeout/empty-response handling and explicit endpoint selection. Evaluate future Nemotron models only when verified artifacts are available. Compare against existing Qwen deployments using equal task budgets and the same independent oracles. Record actual model revision, precision and hardware. Vera RTX PRO Server is an infrastructure evaluation target only: compare existing CPU/GPU hosts, cloud instances and any future server using throughput, memory, energy/cost, isolation and operational requirements. No purchase or migration is authorized by this plan.

## 11. Release qualification tiers

| Suite | Every applicable release | Nightly / extended |
|---|---|---|
| Harness negative controls and coverage | Mandatory | Full mutation set |
| QA end-to-end and exact artifact identity | Mandatory | Expanded corpora |
| Installed UI lifecycle and storage integrity | Mandatory desktop | Fault injection matrix |
| External MCP client | Mandatory applicable API/runtime | Multiple clients |
| Real model inference and authoritative state | Mandatory applicable model paths | Multiple model families |
| OpenShell external agent | After qualification | Full policy matrix |
| Independent adversarial subset | After qualification | Full licensed suite |
| Real-service cross-app workflow | Applicable released operations | Broader services/versions |
| Decision model benchmark | Relevant changes | Full comparison |
| Predictive benchmark | Relevant changes after adoption | Drift and temporal evaluation |

Every release receives a qualification manifest; component-specific suites may be nonapplicable only with explicit rationale. Desktop: seven installer variants, exact signed artifact checks, manual steps separately tracked. Containers: each supported architecture, pinned digest, SBOM/provenance and smoke. Runtime/library: supported language and platform parity, dependency compatibility, QA client integration. No signing until mandatory pre-sign gates and independent black-box checks pass. Post-sign verification must cover changed/rebuilt binaries, published hashes and installation; a rebuild is not automatically equivalent to earlier evidence. GA requires explicit owner approval. Nightly failures are triaged and block promotion when they invalidate mandatory safety or compatibility claims.

## 12. Evidence contract and CI implementation

Proposed machine-readable record (adapt existing qualification schema rather than duplicate it):

```json
{
  "schema_version": 1,
  "run_id": "unique-run-id",
  "candidate": {"commit": "<sha>", "artifact_sha256": "<digest>"},
  "suite": {"id": "qa-e2e", "revision": "<sha>", "dataset_digest": "<digest>"},
  "environment": {"os": "linux", "arch": "arm64", "provider": "actual-provider"},
  "coverage": {"expected": 20, "attempted": 20, "evaluated": 20, "passed": 20, "failed": 0, "skipped": 0, "unevaluated": 0},
  "negative_controls": {"expected": 3, "detected": 3},
  "evidence_class": "real-service-tested",
  "status": "pass",
  "limitations": [],
  "evidence_refs": ["<redacted-evidence-digest>"]
}
```

Illustrative only; numbers are not actual results. Validate count conservation, required coverage, artifact identity, negative controls and evidence existence. Record per-case outcomes and assertion counts separately. Evidence classes: fixture, simulator, source test, installed test, real-service, real-model, independent black-box, manual; classes may coexist but cannot substitute for one another. Keep qualification status separate from product availability.

CI stages: inventory/lock → harness integrity → build → deterministic tests → installed/QA → external client and adversarial tests → real inference → independent black-box → owner signing → published verification → explicit GA decision. Use isolated test accounts, resource quotas, timeout budgets, teardown and redacted logs. Require privacy scan before publication; no personal paths, tokens or private corpora in evidence. Preserve original evidence privately and publish corrections transparently if a claim is invalidated. Never overwrite integrity-bound artifacts. Integrate machine-readable results with the existing website qualification manifest only after review; do not publish planned functionality as released.

## 13. Implementation sequence and deliverables

| Phase | Work | Exit criterion |
|---|---|---|
| P0a | Source/dependency inventory; QA and existing harness audit | Verified inventory and gap report |
| P0b | Harness negative controls; QA mandatory gate | Controls fail broken systems; coverage validated |
| P0c | OpenShell and external benchmark spikes | Reproducible isolated runs, license and compatibility report |
| P1a | Optional adapter and compact independent suite | Security/operational acceptance and review |
| P1b | Decision model benchmark | Baseline comparison and promotion decision |
| P1c | Kumo predictive benchmark | Temporal results and provider decision |
| P2 | Future models/hardware | Availability-triggered assessment |

P0a/P0b can start immediately on separate branches. P0c, P1b and P1c may run in parallel after source verification. P1a depends on successful spike; no mandatory external release gate until its harness is independently qualified. Current stabilization release remains governed by its already established safety and qualification requirements; this research does not add unavailable vendor dependencies.

Deliver: EXTERNAL_QUALIFICATION_ASSESSMENT.md; dependency/license inventory; threat model and test matrix; reproducible scripts/configurations; QA release-gate PR; qualification schema/validator PR; OpenShell spike and optional adapter PR; adversarial benchmark report; decision-model comparison; predictive benchmark report; operational runbook; redacted machine-readable evidence and owner decision log. Use actual repository paths after inventory. Each PR must state scope, exact tested commit, test coverage, known limitations, rollback procedure and whether it changes release behavior.

## 14. Owner decisions and risks

Require approval before adding mandatory third-party dependencies, purchasing hardware, using paid services, transferring private data, changing licenses, enabling persistent learning, or promoting a new provider. Preserve existing AGPL/Commons Clause decisions subject to counsel; review compatibility and redistribution obligations independently. Community retains local governance, basic access controls and isolation; Enterprise retains advanced organizational and granular permission-aware features. Do not make external isolation a substitute for either edition's security.

Risks: vendor announcements without runnable artifacts; benchmark contamination; correlated agent/judge failures; costly CPU inference; external sandbox policy mismatch; credential leakage; predictive data leakage; incomplete evidence; scope creep. Mitigate through pinned artifacts, independent oracles, sealed holdouts, explicit budgets, deny-by-default policy, synthetic data, negative controls and separate branches.

Final acceptance is not a count of passing tests. It is demonstrated coverage of the claimed behavior, reproducible evidence, detection of deliberately broken conditions, and explicit disclosure of what was not tested.

## 15. Current limitations of this plan

This is an expanded implementation proposal based on the preceding discussion, not a fresh audit of NVIDIA repositories or ReDevOps source. Exact product availability, model names, licenses, APIs, benchmark access and repository paths require verification in P0a. No tests have been executed and no integration is claimed complete. Thresholds for model quality and performance must be preregistered after baseline measurement; mandatory security invariants and evidence completeness are non-negotiable. No infrastructure or release artifacts were modified.
