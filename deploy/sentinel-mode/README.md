# Projects directory recovery

## Runtime engineering handoff for OmniNode Revision 2

Sentinel is the execution node. Its timer samples the directory and selects one typed, resource-bound capability. The existing Mission SDK supplies the principal, envelope, budget, dispatch and anchored events. No domain code belongs in the runtime. The local host adapter accepts only a probe or a single conditional restriction over a private pipe. The worker has no network, Docker socket or secrets mount. The host adapter and the pinned worker are trusted together.

The QA process measures an unrelated host user's access, mount sources, read-only flags, container readability, service health, image IDs and deployment script digest. It never reads credentials. This is a separate process on the same host, with no independent signing authority. Five denied checks cover one UID, not every possible principal. The script digest identifies the installed deployment code and cannot establish which process caused drift.

Sentinel correlates the original run, target, authorized node, successful invocation, Mission outcome and fresh readback. It reuses the verified-retest case resolution from PR #762. A digest links the resolution artifact to the complete verification detail. Changed regression samples reference that digest. An uncertain dispatch stays open for reconciliation. A spent grant leaves the finding open for approval. Neither condition triggers a blind retry.

## Installation contract

Install host.py, probe.py and the Sentinel corrective.py, operator.py and live.py modules in a root-owned /etc/sentinel-mode directory. The identity file contains the approved device, inode, uid and gid separated by colons. Keep it outside the worker. Name the host copy of operator.py sentinel_operator.py to avoid shadowing Python’s standard library. The private state directory in host.py belongs to uid 10001 and contains target (projects-secrets followed by device and inode separated by colons) and a dedicated random approval.secret. Preserve all authority, replay and event files across upgrades. Use the primary Sentinel history volume. Confirm the pinned image and deployment digest before installation.

Only on initial authorization run python3 -Es host.py provision once. It issues three actions over 30 days. Never provision from the timer or reset state on upgrade. Run python3 -Es host.py and check the result before enabling sentinel-mode.timer. Disable the timer to stop polling. Review replacement resources or changed deployment scripts before resuming. The worker fails closed on either change.

## Evaluation

Run test_corrective.py with the Sentinel suite. Compare case status, operation count, receipt digest and access checks on an isolated deployment with empty bind fixtures. Keep real production permissions intact. The dashboard's ban dry-run banner refers to CrowdSec, not this operator.

Run replay.py with a previously verified JSON binding on a workstation with local NemoChonk. Only synthetic controls and mode history enter the prompt. The six controls include a repeated input with a failed downstream QA result. Selection accuracy is separate from QA success. The retrieval baseline replays a single matching mode inside the same profile. This small replay is not a deployment benchmark or evidence of general superiority. Keep learned choices offline until evaluated on held-out incidents. Reuse the runtime team's future packaging and parity tests without adding an event bus or a second execution engine.
