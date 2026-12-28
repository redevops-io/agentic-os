# ReDevOps Product Distribution — delivery matrix (2026-11-19)

## Update 2026-12-16: Product A, desktop 0.1.11 (`r0prime-v0.1.12`) is the current release

This section supersedes the 2026-12-10 section below for Product A. Desktop 0.1.11 is built from commit `8cf9e4eb` on `release/0.6.0` with kernel agentic-os 0.8.4 and Context Runtime 0.7.4.

| Channel | State on 2026-12-16 | Evidence |
|---|---|---|
| GitHub release `r0prime-v0.1.12` (macOS arm64 dmg, Windows x64 msi/exe, Linux amd64/arm64 deb/AppImage) | **Available**: current release, GitHub Latest. Published as a prerelease by `release-publish.yml`, then promoted the same day with no rebuild; all 18 asset digests unchanged | Signed release-gate report (`packaging/signing/presign/`, "QUALIFIED WITH LISTED EXCEPTIONS"), Gate S 15/15, published-artifacts acceptance 9/9 (run 49891423931), `deploy/compat/releases.json` |
| macOS signing | **Done, real**: Developer ID Application, Team Q8A92DM4T7, notarized and stapled | Gate S S2 |
| Windows signing | **Done, real**: Azure Trusted Signing, Authenticode with the exact signer CN and the code-signing EKU | Gate S S3 |
| Snap Store `railsapps` | **Available**: 0.1.11 on stable, candidate, beta and edge (amd64 rev 9, arm64 rev 10) | `docs/release/SNAP_STORE.md` |
| Microsoft Store (S-A, MSI) | **Pending**: the signed 0.1.11 MSIs are on R2 under `0.1.11/`; pointing packages 99975916 (x64) and 79577958 (arm64) at them and submitting is the owner's Partner Center step | `docs/release/MICROSOFT_STORE.md` |
| Mac App Store | **Not offered** (`docs/release/MAC_APP_STORE.md`); Apple distribution is the notarized Developer ID dmg | — |
| Windows arm64 direct download, Intel macOS | **Not offered** | — |

## Update 2026-12-10: Product A, desktop 0.1.10 (`r0prime-v0.1.11`) is the current release

The tables below are the 2026-11-19 state. They are kept as written. For Product A, this section supersedes them.

| Channel | State on 2026-12-10 | Evidence |
|---|---|---|
| GitHub release `r0prime-v0.1.11` (macOS arm64 dmg, Windows x64 msi/exe, Linux amd64/arm64 deb/AppImage) | **Available**: current release, GitHub Latest. Published as a prerelease by `release-publish.yml`, then promoted the same day with no rebuild; all 18 asset digests unchanged | Signed release-gate report (`packaging/signing/presign/`), Gate S 15/15, published-artifacts acceptance 9/9 (run 48628431385), `deploy/compat/releases.json` |
| macOS signing | **Done, real**: Developer ID Application, Team Q8A92DM4T7, notarized and stapled | Gate S S2 |
| Snap Store `railsapps` | **Available**: 0.1.10 on stable (amd64 rev 7, arm64 rev 8) | `docs/release/SNAP_STORE.md` |
| Microsoft Store (S-A, MSI) | **Pending**: packages 99975916 (x64) and 79577958 (arm64) point at the 0.1.10 MSIs on R2; Microsoft validation and certification pending | `docs/release/MICROSOFT_STORE.md` |
| Mac App Store | **Not offered**: needs App Sandbox and Mac App Store signing (`docs/release/MAC_APP_STORE.md`); feasibility being reassessed | — |
| Windows arm64 direct download, Intel macOS | **Not offered** | — |


Generated from real, verified state after plan milestones M1–M8 (see `.claude/plans/elegant-yawning-eclipse.md` for the
full plan). Every row cites the evidence for its status; nothing here is aspirational. "Blocked on" names the next
concrete action and who owns it.

## Public downloads and private agent images (2026-12-11)

The desktop application is a public download. The business agents it can start are not: their container images are
private, and pulling them needs an account that has been granted read access.

| Piece | Where it comes from | Access |
|---|---|---|
| Desktop installers: macOS dmg, Windows msi/exe, Linux deb/AppImage | GitHub release `r0prime-v0.1.11` | Public download, no account |
| Desktop snap `railsapps` | Snap Store, stable channel | Public install, no account |
| Control plane and Projects inside the desktop app | Bundled in every installer | Public, part of the download |
| `redevops-projects` image (Projects and dashboards) | GHCR, signed | Public pull |
| OSS cores: Twenty, Metabase, Postiz, Postgres, Redis, Caddy | Docker Hub, pinned by digest | Public pull |
| Six business agents and the operating console (`ghcr.io/redevops-io/agentic-*`) | GHCR | **Private.** An anonymous pull is refused (HTTP 401/403). Needs a GitHub account with read access to the packages and a registry login |

Which desktop builds touch the private images: only the Linux snap, through its Apps screen (`deploy/apps/compose.yml`).
The macOS, Windows, deb and AppImage builds have no Apps screen and contain no agent code. Without registry access the
desktop app works fully; only the Apps screen cannot start agents, and it says why.

Signing in to the registry:

* Self-hosted `deploy/apps`: `docker login ghcr.io` on the Docker host.
* The snap: the app's bundled Docker client keeps its own login, so a `docker login` outside the app is not used by it.
  Sign in with `snap run --shell railsapps -c 'docker login ghcr.io'` (verified in a real confined run, 2026-12-11).
  The snap also needs `sudo snap connect railsapps:docker docker:docker-daemon` (tested with the Docker snap; snapd's
  own system slot for a host Docker was not tested) and the user in the `docker` group.

## Product A — rAIls Runtime + Apps Suite (Agentic Apps R0-prime)

| Artifact | Build | Sign | Test | Publish | Store | Blocked on |
|---|---|---|---|---|---|---|
| Windows MSI/EXE | DONE — `windows-signing-r0prime.yml`'s `collect`/`apply-and-rebuild` | **DONE, real** — Azure Trusted Signing, chain to Microsoft's root, `signify` verification PASS (hash, signature, chain, EKU, exact CN, RFC 3161 timestamp). Repeated, successful real runs. | Install/uninstall/regression: DONE (`packaging/acceptance/windows-r0prime/`). Upgrade: `native-upgrade-test.yml` exists (M8) but **not yet dispatched** — unverified. | `release-publish.yml` exists (M3), gated on the distribution gate + UI source publication, **not yet dispatched**. The repo has other GitHub Releases (`v0.6.1`, `v0.4.x`, ...), but none for the R0-prime line — this would be the first. | S-A engineering-ready (offline WebView2, silent install, publisher metadata, real signing — all verified for real). No Partner Center account. | Owner: dispatch `release-publish.yml` when ready; open a Partner Center account (D-MS-1) for S-A submission. |
| macOS DMG | Not built for R0-prime. Script exists (`sign_and_notarize_r0prime_macos_v3.sh`), never run with a real identity. | **Not done** — no real Apple Developer ID credentials exist in this repo (checked: only one GitHub Environment, `windows-signing`; no macOS-signing environment at all). | None. | None. | Mac App Store: `docs/release/MAC_APP_STORE.md` states the product **cannot be submitted as-is** (sandboxing/entitlement rework, 4–8 weeks) — explicitly deferred, not pursued this release (plan M7). | Owner: provision Apple Developer ID signing credentials (certificate + notarization API key) before M5 can proceed at all. |
| Linux .deb / AppImage | DONE — `native-packaging.yml` | Not signed (no Linux signing requirement identified). | Install: DONE (`packaging/acceptance-ubuntu.sh`). Upgrade: `native-upgrade-test.yml` (M8), **not yet dispatched** — unverified, likely needs iteration (two full native builds, new workflow). | Same as Windows (`release-publish.yml` could attach the .deb too; not yet done). | N/A | Dispatch and iterate on `native-upgrade-test.yml`. |

## Product B — Edge Sentinel / redevops-qa / Projects

| Artifact | Build | Sign | Test | Publish | Blocked on |
|---|---|---|---|---|---|
| Edge Sentinel (`ghcr.io/redevops-io/edge-sentinel`) | DONE | **DONE, real** — `oci-edge-sentinel.yml`, keyless cosign + build provenance attestation | DONE, two independent paths: standalone-only (M8, new, passing — found and fixed a real secrets-permission bug on first real run) and inside the combined bundle (`combined-install-e2e.yml`, passing) | `v0.6.3` published | None known |
| redevops-qa (separate repo, `redevops-io/redevops-qa`) | DONE (that repo's own `oci-release.yml`) | **DONE, real** — same shape (cosign, SBOM, attestation) | That repo's own CI is green as of this check (`main` branch, all recent runs `success`) | `v0.6.2` published | Pre-release status (`LICENSE.md`: "the public licence of the finished product is not final"); narrow, gated-demo-only integration with Edge Sentinel by its own design, not a general engine |
| Projects UI (desktop app's bundled copy, `packaging/projects_ui.lock.json`) | DONE — locally built, richer than the public release (accessibility series + mission drill-down views) | N/A (not a signed artifact; part of the signed desktop installer above) | Covered by the desktop installer's own tests | **`source_commit_published: false`** — this build's source has never actually been published. `release-publish.yml` (M3) treats this as a hard block on any real distribution release regardless of the legal gate passing. | Owner: decide whether to publish the source commit (a `redevops-projects` repo action) before any real distribution release |
| Combined bundle (`ghcr.io/redevops-io/redevops-ts`) | `oci-redevops-ts.yml`. The earlier `oci-redevops-ts-bundle.yml` (M4) was dispatched once, successfully, on 2026-11-19 from `release/0.6.0` (run 44561005270, bundle `0.1.2`), and was retired on 2026-12-03 *(corrected then: this row had said it was never dispatched)*. | That run signed and attested the artifact it published. `oci-redevops-ts.yml` signs, verifies and attests the bundle artifact from its next publish: staged first, smoke-tested by digest, the version tag only on that verified digest. Its keyless path for the artifact has not run for real yet. | The file-secrets install path is tested and green (`combined-install-e2e.yml`'s `combined` job). The single-pull OCI path was smoke-tested by that run (`bundle-bootstrap.sh` against the freshly published artifact), as `oci-redevops-ts.yml` does on each publish. | `0.1.0` by hand (2026-11-15, per `bundle-bootstrap.sh`'s own comment), `0.1.2` by the retired workflow, later versions by `oci-redevops-ts.yml`. | Verify the first artifact `oci-redevops-ts.yml` signs (`deploy/combined/README.md`). |

## Shared release infrastructure

| Item | Status |
|---|---|
| `pins-05` ("no workflow may publish") | Narrowly reversed (M3), owner-approved: `tests/test_workflow_no_publish.py`'s `PUBLISH_ALLOWED_WORKFLOWS`/`OIDC_SIGNING_WORKFLOWS` name exactly `windows-signing-r0prime.yml` (signing only, never publishes), `oci-edge-sentinel.yml`, `release-publish.yml`, `oci-redevops-ts-bundle.yml` (retired 2026-12-03; the bundle is published by `oci-redevops-ts.yml`). Every other workflow is still fully refused. |
| Legal/distribution gate (`packaging/check-distribution-gate.py --distribution --about-slots`) | **Passes** — all 21 decisions DECIDED with valid signatures, verified directly (not just by a stale doc). `docs/release/RELEASE_INVENTORY.md` (a dated 2026-11-05 snapshot) and `docs/release/MICROSOFT_STORE.md` both corrected to match this (M6). |
| D-LIC-16 ("do not distribute the QA bundle") | Predates `main`'s later Edge Sentinel/redevops-qa integration work (M1's port). **Still needs owner re-confirmation** — not resolved by this matrix. |
| Independent installability ("neither product requires the other") | Product B → standalone: verified (M8, new CI job, found a real bug on its first run). Product A → without Product B: implicitly true (the desktop build never references `apps/edge-sentinel`/`agentic_os/products` at all; `packaging/acceptance/*` never touches them) — no dedicated negative-check added this round. |
| Acceptance testing gaps closed | Edge Sentinel standalone-only CI (M8). Native upgrade test exists for Product A but is unverified (M8). |
| Acceptance testing gaps still open | `native-upgrade-test.yml` has never been dispatched — budget ~90 min, likely needs iteration (same discipline the Windows signing pipeline needed across 8 PRs before it worked). |

## What's actually ready to ship vs. what needs a decision

**Ready, pending only a dispatch (your call, no further engineering needed):**
- `release-publish.yml` — would create a real GitHub Release of the signed Windows installers, *if* you also resolve the UI source-publication gate (gate 2) or decide to relax it.
- `oci-redevops-ts.yml` — publishes the combined bundle; the next version is the first it signs as an artifact.

**Needs your decision before it can ship:**
- Publish the Projects UI source commit (or decide the gate should not block on it) — **in flight**: PR #698 re-pins it to a
  published public commit (the original local commit was lost in the 2026-11-07 scratchpad wipe), not yet merged.
- Re-confirm or supersede D-LIC-16 for the QA bundle.
- Open a Partner Center account if you want to pursue the Microsoft Store (S-A) — see
  `docs/release/PARTNER_CENTER_SUBMISSION_CHECKLIST.md` for what to gather first and the engineering steps (a fresh signing
  run, dispatching `release-publish.yml`) that still have to happen before a real submission, not just the account.

**Needs your action before engineering can even start:**
- Provision real Apple Developer ID signing credentials (M5) — no macOS signing environment exists in this repo yet.

**Explicitly not pursued this release:**
- Mac App Store (M7) — the product cannot be submitted as-is; Developer ID + notarization is the realistic macOS channel once M5's credentials exist.
- MSIX / Microsoft Store S-B — no code exists beyond a draft manifest; S-A is the recommended path.
