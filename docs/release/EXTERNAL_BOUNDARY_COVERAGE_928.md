# #928 (fail closed at the external trust boundary): what is covered, where

Scope: the change ported to the release line in #931 and shipped in desktop r0prime-v0.1.8 (build commit 1169e89c). It states what has been verified at source level, what has been verified in the shipped desktop runtime, and what is **not** claimed. Facts are from the tree at 1169e89c and from runs recorded in the qualification evidence.

## What the change is
In `agentic_os/app_kit/registry.py` and `conformance.py`:
- **N2**, both directions, blocking for every app: the operator may not execute a capability the manifest does not declare, nor the manifest declare one the operator lacks.
- **N12, N13, N14** apply to an app registered through `AppRegistry.register_external(manifest, operator)`: a side effect must declare who decides (approval or a control point) and which permissions a caller needs, and the operator name must match the manifest and must not take a bundled app's name. For bundled apps N12 to N14 are reported as non-blocking findings.

## Source level: verified
- `tests/test_portable_app_authorization_boundary.py`: 14 tests pass on the release-line tree. Two of them (HTTP `/invoke`) needed an explicit non-waiving test policy for this line's `/invoke` gate (`invoke_gate.py`); their assertions are unchanged.
- Mutation check: with the pre-change `conformance.py` and `registry.py` restored, 13 of the 14 tests fail or error.
- The full CI suite on the PR (#931), including `tests/test_edition_boundary.py`, passed.

## Shipped desktop runtime: what is and is not exercised
- The code is **present** in the signed artifacts (the build manifest ties them to commit 1169e89c).
- It is **not on any execution path the desktop runs.** At 1169e89c, outside tests and docs, `register_external` is defined and mentioned in comments and has **no caller**. `AppRegistry.register` is called only by `build_suite_app` (the business-apps suite server) and, through `register_app_manifest`, by per-app servers; the desktop sidecar reads the default registry (`agentic_os/mission/runtime.py`, `agentic_os/projects_api.py`) but registers nothing in it, so it iterates an empty set.
- Therefore, for the desktop, #928 changes no behaviour on a path a user reaches. What was verified about the shipped desktop is that nothing it does regressed: 7 installer variants passed upgrade acceptance over r0prime-v0.1.7; the signed sidecar starts in the production profile; `agent connect` and the bridge work; and the application-install approval path (agent proposes, person decides) passed 18 of 18 on the signed binary (rehearsal), with the person's real run in the native approval test.
- That approval path is the existing governed-writes mechanism for `apps.request_install`. It is **not** the external-registration boundary and does not go through `register_external`.

## Where #928 takes effect at runtime
In deployments that boot apps through `AppRegistry.register` (the business-apps suite, per-app servers): N2 is now blocking there at boot, and an app that violates it does not start. Those deployments are **not** part of the desktop artifact and were not run for this release; their coverage is the source-level tests above and the suite's own tests.

## Not claimed
- No production validation of external registration: there is no production caller, so no shipped product path registers an external, portable, installed or imported app through `register_external`. The imported-application route of the desktop (`/api/applications-import`) takes data and view definitions with no code and does not call it.
- No claim that N12 to N14 protect a shipped path today. They protect the function's contract for the day a caller is added; when one is, that caller needs its own test through the product.
