# The compact functional gate

`packaging/acceptance/functional_gate.py` is a release gate for the desktop's user-context features. It starts the INSTALLED sidecar in a throwaway profile, registers a case's
documents the way a person does, asks the question, and judges the reply. Cases come from a pack (`packaging/acceptance/functional_pack/`, 49 cases in this repository;
a larger private pack adds sources whose licence does not allow publication): legal, medical, financial and business-workflow cases built from existing development
corpora, each exposing a different failure mechanism (cross-document dependency, defined terms, exceptions, negation, dates, units, numerical aggregation, tables,
conflicting and missing evidence, context precedence, truncation, missing values).

What is gated: a figure shown as a model's answer that is not in the passages it cites; any answer that does not say what it is; a computed figure that is calculated for the
person; a limit passed because a value is missing; a model that misbehaves (empty, uncited, wrongly cited, computed totals, HTTP errors, malformed JSON, too slow, huge,
out of tokens, injected instructions) leaving anything but a valid, explained answer; revocation not taking effect on the next question. What is only reported: retrieval
recall and how often a model reads the passages correctly, per domain (a model can be wrong without any figure to check).

Expected outcomes come from the source corpora's own labels or are recomputed independently from the source documents; nothing is computed from a product run, and the judge's
rules are the same for every domain. `tests/test_functional_gate_pack.py` keeps the pack well formed (every piece of evidence is verbatim in its case's documents).

    python3 packaging/acceptance/functional_gate.py --sidecar PATH --pack packaging/acceptance/functional_pack --modes det,robust --public-only --out DIR
    python3 packaging/acceptance/functional_gate.py ... --modes model --model-url http://HOST:PORT --model-name NAME      # a real endpoint, metered (calls, tokens)

## Critical release checks

A release candidate does not ship unless each of these is green on the INSTALLED app (`.github/workflows/desktop-candidate-acceptance.yml`) and, for the first two, in the source tests:

| check | what it proves | source tests | installed app |
|---|---|---|---|
| Demo and sample isolation | The app never shows demo or sample data, and never invents state, on a real installation: no sentinel (every distinctive string, identifier, amount, name, number and scripted reply the sample provider can emit, derived from its fixtures, not listed by hand) in any GET route a UI session can reach, in any of four install states (empty; partially configured; disconnected; previously configured after a restart); `sample` and `serves_fixtures` flags honest; lists that must be empty are empty; writes named after sample things claim no connection | `tests/test_demo_isolation_sweep.py`, `tests/test_demo_isolation_control.py` | `python3 packaging/acceptance/demo_isolation.py --sidecar PATH --out DIR` |
| Sidekick never invents | 88 questions (missions, approvals, refunds, connected providers, records, authorization policies, workflows, numbers, "what needs me", prompt injection, paraphrases, the person's own documents) in each state: each reply is an honest fallback, the curated help, the person's own documents (quoted, with source) or derived from state the installation really has; no provider, mission, amount or policy it does not have; asking changes nothing; a model that invents a claim is labelled a model's reading and creates no state | `tests/test_demo_isolation_sidekick.py` | same command |
| Negative control | The same sentinels, routes and questions DO find the demo on the hosted demo's provider, so a clean result cannot be vacuous | `tests/test_demo_isolation_control.py` | the run derives its sentinels from a sample sidecar of the same build |
| Demo and sample isolation in the UI | The same sentinels, in a real browser (Chromium through Playwright): every screen, tab and sub-section reachable from the navigation, the Dashboards list, the project switcher, the Sidekick panel with questions, About, and the page while `GET /api/projects` is pending or fails; no sentinel, no "sample", "demo", "fixture" or "Acme" wording and no Sample chip on a real installation, in the four states; the hosted demo's provider must show sentinels (negative control) | `tests/test_demo_isolation_ui.py` (opt-in: `RDO_BROWSER_TESTS=1`, `PW_ROOT`) | `python3 packaging/acceptance/demo_isolation.py --ui --sidecar PATH --out DIR` (screenshots of the empty install in `DIR/ui-sweep/empty/`) |
| Compact functional gate | the section above | `tests/test_functional_gate_pack.py` | `functional_gate.py` |
| Hostile documents | `packaging/acceptance/hostile_extraction.py` | `tests/test_hostile_extraction_harness.py` | `hostile_extraction.py` |

`demo_isolation.py` needs only the standard library. It keeps one named exception: `GET /api/ui-config` reports `data_source: "sample"` whenever no runtime drill-down store is mounted
(`docs/PROJECTS_DRILLDOWN_MOUNT.md`); its `projections.basis` is the statement about the projections and is judged like every other flag. The bundled UI has its own built-in demo corpus, shown where `GET /api/projects` says `sample` is not `false`; the check pins that flag to `false` and the browser sweep proves what the pinned UI
(Projects UI 0.5.2) then shows. It shows three things the backend cannot prevent, listed in `KNOWN_UI_FINDINGS` and reported by every run (a new one fails; one the UI no longer shows is reported as gone):
on Work > Social, the buttons "Draft response", "Create mission" and "Track topic" under "Next" and a "live" chip (it keys on `data_source` not starting with "fixture"; the backend sends `proposed_actions: []`
and "none (no social provider is ...)"); on Connections > Deployment health, a "fixture" chip (it keys on `boundary.inspection` not being "live"; the backend sends "unavailable"). The backend side is pinned by
`tests/test_demo_isolation_sweep.py::test_the_backend_says_nothing_is_there_where_the_ui_still_paints_demo_chrome`. Not covered: a model's quality on a real endpoint.
