# VibeXGen integration plan (Phase 0 deliverable, 2026-12-01)

Scope: take VibeXGen from a standalone app to a native, cross-app part of the rAIls Apps desktop, for the first **feature** release after desktop 0.1.9 (0.1.10 is in qualification and is not touched by this work). This document is a plan. Nothing in a release branch, pin, signing script or workflow was changed, nothing was published, and the live publisher repository was only read. Companion files: `DEPENDENCIES.md`, `LICENSING_REGISTER.md`, `PACKAGING_COSTS.md` (measured), and, kept privately because it names private repositories and paths, `REUSE_MAP.md`.

## 1. Summary

**What exists and is real.** A private application repository with an editor (loopback web UI, plan engine, ffmpeg editing core, brand mark, AI label burned from lineage) and a second entry point, the `visual.*` operator the runtime drives (approval-gated generation, tenant-owned files, a token-gated download with the file's SHA-256). Its suite passes (595 passed, 14 skipped for missing external services, run here). The publishing workflow W3 (a person approves the exact bytes of an exported file, Postiz draft or schedule, tracked link, lead in W1) exists on an unmerged integration stack and passes its 80 tests (fixture-level; its real-VibeXGen test passes with an LGPL ffmpeg). The desktop already exposes `media.*` and `social.*` capabilities to Sidekick when a VibeXGen and a Postiz writer are configured.

**What does not exist.** The installed desktop mounts none of it. The editor has no describe route, no tenant and no authentication; the operator binds all interfaces and keeps approval replay memory per process. The AI label is the exporter's record, not a verified fact about the pixels. The article's scene-graph editing claim has no reproducing benchmark in `redevops-benchmarks` (verified absent); a synthetic 20-scene benchmark and a stdlib-only package exist on draft branches (153 and 38 tests passed here). The default `brew install ffmpeg` on a Mac cannot burn the label (no `drawtext`, measured).

**Recommendation in one paragraph.** One core library, two thin front doors, **one native binary**:
1. Extract an `Engine` and an `AssetService` (describe, list, download policy, provenance, label verification) into the core so the editor and the operator cannot disagree; the contract's schema lives in the public `runtime-contracts` repository.
2. Phase 1 uses the launcher's existing mechanism for apps: a **`media` Compose profile built on the user's machine** (no image is published), so the whole cross-app workflow can be qualified against **real isolated services** (VibeXGen operator with real ffmpeg, a real Postiz, a real Twenty) before any native work, and W3 is mounted in the installed desktop behind an opt-in directory exactly as W1 is.
3. Phase 2 ships the **unified sidecar** (editor and operator in one PyInstaller onefile) as a second launcher-managed child with the same lifecycle contract as the main sidecar; measured cost on macOS: **+23.8 MB in the dmg (+53%)**, versus about +0.5 MB (computed) for mounting the core inside the existing sidecar, which is the alternative the owner should consciously reject or accept (decision D-3).
4. ffmpeg stays **user-supplied** in the first feature release, with a first-run capability check; the LGPL bundle (+15.3 MB measured on macOS, not relocatable yet) is investigated separately.

## 2. Verified starting point (what the plan builds on)

| Fact | Evidence |
|---|---|
| Release line: desktop 0.1.9 is tagged `r0prime-v0.1.9` (a prerelease; its asset names say 0.1.8); one launcher with one `Server` state, one `externalBin` sidecar, apps as Compose profiles | `release/0.6.0` at the 0.1.9 merge; release assets read |
| Installed desktop opens the UI in the system browser at a loopback port with a single-use launch code; the child gets `PROJECTS_PORT=0`, an stdout hand-off line, a stdin tether, its own process group or Job Object, and is proved by an HMAC handshake before anything opens | `docs/LOCAL_API_SECURITY.md`, `capability.rs`, `launch.rs` |
| W1 is mounted by opt-in: `AGENTIC_OS_W1_DIR` leads `projects_api` to `w1_service.install_from_env(...)` and registers its context capabilities; W3 has the parts and a worked example (`tests/w3_world.py`) but no `install_from_env` | `projects_api.py` and `W3.md` section 10 |
| The integration stack W3 sits on is **not merged**: W3 is 637 commits ahead of `main`, stacked on I-1 to I-5, W1, the boundary migration and the UI contracts (open PRs #944, #947, #948, #949 among them) | git |
| Pins disagree: `main` contracts v0.3.14, `release/0.6.0` v0.3.17, W3 v0.3.18 and a discovery-runtime tag (v0.1.22) that is not on the public repository | `DEPENDENCIES.md` section 5 |
| Real-service harness exists on an unmerged branch: compose project `aosreal`, loopback ports, images by digest, evidence outside the repository; parts for Twenty and Chatwoot only | `qual/int-real-services` |
| Existing editor sidecar: onedir, console, fixed port 8765, no handshake, excludes the runtime | `desktop-sidecar` workflow and spec |

## 3. Architecture

### 3.1 Shared implementation: one core, two thin front doors, one binary

Rejected: **one service with two auth modes on one listener.** The editor's safety rests on "only this machine, only this browser"; the operator's on "a signed single-use approval bound to the inputs". Mixing them on one open listener makes each depend on the other being configured right.

Chosen:

```
vibexgen core (library)
  Engine         settings, ffmpeg discovery and capability probe, catalog, executor, memory guard, backends
  AssetService   store, provenance record, describe, list, download policy, label verification, export state
  Contract       vibexgen.asset/1 models and JSON schema (schema owned by runtime-contracts)
door 1  editor    UI + plan API              auth: local session (native) | loopback + host check (dev)
door 2  operator  visual.* /invoke, assets   auth: bearer + tenant header + signed approvals (hosted, Docker)
        native    both doors on ONE loopback listener, behind the launcher's local capability; the peer
                  (the main sidecar, for W3 and Sidekick) authenticates with a per-run service token
binary  vibexgen-sidecar  (editor by default; `operator` or `native` mode by argument; measured as one onefile)
```

Rules that make the doors unable to drift: one `Engine` builder used by both (today each assembles its own), one media-type table, **one download-policy function** (only a finished export; an AI-made file only with a verified label; the tenant must match; a discarded asset is gone) called by every route, one provenance schema written by the executor and delivery, a parity test that asks both doors about the same asset and requires equal answers.

Native mode keeps the editor's UI and API and adds the asset contract and the operator capabilities under the same loopback capability gate. The operator's approval check needs the same secret the runtime uses; the launcher hands it to the child over the stdin pipe or the environment, never argv. Whether the native binary imports the runtime subset or vendors the few modules it needs is decision L-02 in the register; the measured unified binary imports the subset (363 modules, +7 MB over the editor alone).

### 3.2 Asset describe, list and download contract (`vibexgen.asset/1`)

Owned by `runtime-contracts` (public, with a JSON schema and tests), implemented once in the core, consumed by W3's `LedgerAssetSource` and by Sidekick.

| Field | Meaning and rule |
|---|---|
| `asset_id` | 32 hex, opaque; never a path or URL |
| `tenant` | the owner; required on every exported asset. Native single-person installs use one fixed local tenant; an editor-made asset is claimed by that tenant at creation (today uploads have no owner) |
| `kind`, `media_type`, `bytes`, `sha256` | of the stored bytes; the hash is computed at write, stored in the record, and re-checked on read when size or mtime changed; immutable once exported |
| `media` | width, height, duration_s, fps, audio present (from a probe at write) |
| `created_at` | UTC, written at adoption |
| `export` | `state` (`intermediate`, `exported`, `discarded`), `target` (the platform preset), `validation` (ok, problems), `brand_mark` |
| `ai` | `generated` (derived from lineage, never from a caller); `label.mode` (`burn` or `none`), `label.text`; `label.verification`: `method` (`exporter_record` today; `frame_probe` as planned), `frames_checked`, `result`, `at` |
| `lineage` | parents as `{asset_id, sha256}`; the steps with tool name, `params_sha256` and tool version; the prompt (or its hash and a flag saying whether it is stored) and seed |
| `generation` | provider, **model name and revision, licence identifier, the licence gate that was accepted**, backend egress hosts, cost if known |
| `tooling` | VibeXGen version, ffmpeg version, build licence from `-L`, H.264 encoder used, `drawtext` available, platform |
| `integrity` | `record_sha256` over the record including the file's SHA-256, plus an HMAC under a per-install key, so editing the sidecar JSON by hand is detected; verification result on read |
| `download` | `GET .../content` with a scoped token (`assets:read`, separate from the control token), tenant, `ETag` and `X-Content-SHA256`, `Range`, optional `If-Match: <sha256>`; refuses with a stated code: `not_exported`, `ai_label_missing`, `tenant_mismatch`, `integrity_failed`, `discarded` |

Label verification: record what the exporter did (today), then add a probe that decodes a few frames and checks the label's region against a render of the label (position, size, contrast), written into `ai.label.verification`. A machine-readable mark (C2PA or metadata tags) is a plan item and a counsel item (L-14). **Not claimed:** that a burned label cannot be removed by someone with the file.

### 3.3 How Sidekick drives editing

Everything goes through descriptors in the gateway registry (data with schemas, `additionalProperties: false`, asset ids only, never a path or address). Existing and kept: `media.library`, `media.assets`, `media.inspect`, `media.import`, `media.compose`, `media.export`, `media.request_generate`, `media.request_status`, `social.channels`, `social.posts`; grants `media.read`, `media.edit`, `media.generate`, `social.read`, `social.propose`. New, each with effect, approval mode, permission and provider marker like the W3 pair:

| Descriptor | Effect | Approval | Purpose |
|---|---|---|---|
| `media.inspect` (extended) | read | none | returns `vibexgen.asset/1` |
| `media.brief` | none (proposal) | none | turns the person's instruction and the context keys the person allowed (the user-context store) into a brief card: what will be made, from what, for which platform, cost and model, where prompts go |
| `media.edit` | deterministic edit | none (no model) | an instruction becomes a plan by the rules planner; returns the plan and the new asset |
| `media.discard` | removes an asset | required (compensation of generation) | |
| `media.verify_label` | read | none | re-checks hash, integrity and label |
| `social.post.draft`, `social.post.schedule` | publication | mandatory, per action, bound to the bytes (W3) | |

Editing an existing file: the person adds it through the editor's upload or the launcher's file picker; Sidekick can only name an asset id or a library item. Generation always passes the approval gate; export always labels AI lineage.

### 3.4 Mounting W3 in the desktop

* **Phase 1 (no launcher change):** a new `agentic_os/integration/w3_service.py` with `install_from_env`, opt-in by `AGENTIC_OS_W3_DIR` and requiring the W1 service's boundary, next to the W1 block in `projects_api.py` (the `if capability is not None:` section that already mounts W1 and the user-context routes). It builds `PublishingPolicy(assets=LedgerAssetSource(Ledger(state_dir), VibexgenOperator.from env), channels=channel_lister(bindings, secrets, ...), ledger=PublicationLedger(path))`, installs it on the boundary, sets the Postiz adapter, registers `publishing_capabilities` and the descriptors, and returns the approval policies for the existing merge. The VibeXGen endpoint and tokens come from the person's binding (secret references), exactly like Postiz's.
* **Phase 2:** the launcher tells the main sidecar where the VibeXGen child is: a capability-gated local route that takes the endpoint and a per-run service token after the child's handshake; W3 then needs no manual binding.
* The preview route, the publication card and the campaign screen belong to the UI repository (W3 section 9 gaps).

### 3.5 Release-line files that would change (listed, **not changed**)

On `release/0.6.0` (and so on the line of the next feature release):
* `agentic_os/projects_api.py` (the W3 mount; today's media gate on the `vibexgen` and `postiz` writers stays); new `agentic_os/integration/w3_service.py`; the whole integration stack (I-1 to I-5, W1, W3, UI contracts) must be on the line first.
* `pyproject.toml`, `packaging/requirements.in`, `packaging/requirements.lock`, `packaging/git-pins.json`, `packaging/PINS.md` (runtime-contracts tag, discovery-runtime tag, the VibeXGen commit when it is a source input).
* `deploy/apps/compose.yml` (a `media` profile) and its invariant test `tests/test_apps_compose_profiles.py`; `deploy/launcher/src-tauri/src/main.rs` (`INSTALLABLE_APPS` and `agent_service_name`).
* Phase 2 only: `deploy/launcher/src-tauri/tauri.conf.json` (`externalBin`), `launch.rs`, `lifecycle.rs`, `main.rs` (a second child state and commands), `tests/test_launcher_tauri_config.py`, `tests/test_launcher_lifecycle_static.py`, `packaging/build-sidecar.sh`, `packaging/stage-sidecar.sh`, `packaging/redevops-sidecar.spec` (only if the core is mounted in-process), `packaging/check-sidecar-lifecycle.py`.
* Signing (Phase 2): `packaging/signing/sign_and_notarize_r0prime_macos_v3.sh` (two entries in `Contents/MacOS`), `sign_windows_r0prime_v3.sh` (roles by file name), the authorization scope and its pinned script hash, `docs/MACOS_ENTITLEMENTS.md`, `tests/test_macos_entitlements.py`.
* Gate and notices: `packaging/distribution-gate.json` (new VibeXGen entries), `packaging/SOURCE-OFFER.md` inputs and `packaging/sbom/*`, `packaging/notices/*` (components, About slots), `docs/legal/*`, `LICENSING.md`.
* Workflows: `.github/workflows/native-packaging.yml`, `launcher-native.yml`, `desktop-shell.yml`, `release-publish.yml`, `oci-release.yml` (a `media` image only if one is ever published).
* UI: the pinned Projects UI bundle (`packaging/projects_ui.lock.json`, `ui-bundle-source.json`, `ui-artifacts/*`) when the publication card, preview and campaign screens land in the public UI repository.

## 4. Work packages

Owners are workstreams, not people: **VX** (VibeXGen repository), **INT** (agentic-os integration), **RC** (runtime-contracts), **UI** (Projects UI), **REL** (release workstream; not this one).

### Phase 1: functional integration (Docker `media` profile as the dev and qualification environment)

| WP | Work | Repo and branch | Depends | Size |
|---|---|---|---|---|
| 1.0 | Resolve the pin matrix: one runtime-contracts tag, one discovery-runtime tag that exists, the exact agentic-os commit the operator is built against; hash-locked requirements | VX `chore/pins-qualified`; INT | the stack's merge plan | S |
| 1.1 | Extract `Engine` and `AssetService`; make both doors use them; one download policy; parity tests; keep all 595 passing | VX `feat/vx-core-shared` | 1.0 | M |
| 1.2 | `vibexgen.asset/1` schema and models in the public contracts repo; implement describe, list, download; tenant claim for editor assets; provenance with model and tooling facts; integrity record; hash-on-read | RC `feat/media-asset-contract` (tag), VX `feat/vx-asset-contract` | 1.1 | M |
| 1.3 | Label verification (`frame_probe`), bundled font, deterministic label; cropped, missing and overlaid cases fail | VX `feat/vx-label-verify` | 1.2, L-12 | M |
| 1.4 | Operator hardening for the profile: loopback publish only, durable replay database, secrets by file, health with the capability report (ffmpeg, encoder, `drawtext`) | VX `feat/vx-operator-hardening` | 1.1 | S |
| 1.5 | `media` Compose profile, image **built locally** from a source archive (no publication), a service named for the profile, the secrets generated like Postiz's | INT `feat/media-profile` | 1.4, L-09 | S |
| 1.6 | W3 mount in the installed-style app (`w3_service.install_from_env`, opt-in); W3 reads the contract through the operator client; the installed-style driver proves the card shows the SHA-256 | INT `feat/w3-mount` | the stack, 1.2 | M |
| 1.7 | Editor surfaces: export-for-platform with the label state, asset library with lineage and hash, "propose for publishing" that only creates the proposal; visual alignment with the rAIls UI tokens | VX `feat/vx-editor-surfaces`; UI `feat/media-surfaces` | 1.2 | M |
| 1.8 | **Real isolated services run** (section 5, gate G1.5): extend the real-services harness with a VibeXGen part and a Postiz part, add a destination Postiz can really publish to in isolation, reuse the real Twenty part for leads | INT `qual/vx-real-services` | 1.5, 1.6, the harness branch | L |
| 1.9 | Record the run in the integration qualification manifest as a **new** record with its own class, never an edit of an old one | INT | 1.8 | S |

### Phase 2: native desktop delivery

| WP | Work | Depends |
|---|---|---|
| 2.1 | **Native mode of the unified sidecar:** `serve --exit-on-stdin-eof`; port 0 and the stdout hand-off JSON line; HMAC handshake and single-use launch codes by reusing the main sidecar's local-capability code (pinned import) rather than a second implementation; per-run peer service token; no console window | 1.1, L-02 |
| 2.2 | **Launcher:** a second child state started on demand ("Open VibeXGen"), stopped on idle and on quit; same process group or Job Object, tether and stale-listener refusal; version compatibility: the sidecar reports app version and contract versions, the launcher refuses a mismatch; restart with bounded backoff and a stated failure after three | 2.1, REL window |
| 2.3 | **Crash recovery:** a durable run journal in the editor (today runs are in memory), idempotent exports keyed by plan hash, orphan temp cleanup, an unknown outcome is shown, never retried silently | 2.1 |
| 2.4 | **Resource limits:** the memory guard (exists), one heavy render at a time (exists), an ffmpeg thread and time cap, a Job Object memory limit on Windows, nice and cgroup limits on Linux where available, an honest "not enforceable" on macOS beyond the guard | 2.1 |
| 2.5 | **ffmpeg discovery panel:** the found programs, their `-L` licence, version, H.264 encoder that works, `drawtext`, `subtitles`, per-OS install guidance (Homebrew's default lacks `drawtext`); a hard stop before an export that must carry a label | 1.3 |
| 2.6 | **Packaging and signing:** the unified onefile through the pinned wheelhouse; SBOM, notices, source offer for the exact commit; macOS inside-out signing with the new role and the entitlement question; Windows role by file name; Linux unsigned as today; measure installers on all three OSes (section 6 of `PACKAGING_COSTS.md`) | L-01, L-07, L-08, REL window |
| 2.7 | UI parity: the editor opened by the launcher beside the main UI, one design language; no console program, no Docker for ordinary native editing | 1.7 |
| 2.8 | The LGPL ffmpeg investigation to a measured Windows and Linux result (CI only) and a relocatable macOS build | L-05 |

Alternative to 2.1 to 2.6 (decision D-3): **mount the core in the existing sidecar** (about +0.5 MB, no new binary, no launcher change, no new signing role, lifecycle inherited) at the price of weaker isolation (a heavy render shares the control plane's process unless run in a child), release coupling (a VibeXGen fix needs a sidecar release) and wheelhouse version coupling.

### Phase 3: cross-app workflows

| WP | Work |
|---|---|
| 3.1 | Content creation from instructions and business context: `media.brief`, generation approval card (spend, model, where the prompt goes), export, proposal |
| 3.2 | Editing existing media through Sidekick: upload or pick, `media.edit`, `media.compose`, export, inspect |
| 3.3 | Asset inspection and provenance in the UI: lineage, hash, label verification, model licence, integrity result; the preview route that serves verified bytes |
| 3.4 | Publishing: Postiz (self-hosted `content` profile or the person's instance) and **direct provider credentials** as boundary adapters (structure from the live publisher repository only), explicit per-action authorization, per-platform restrictions and warnings, AI-label handling including the platforms' own disclosure toggles where the API allows; `social.post.cancel`. Metered "Easy Integrations" are not a prerequisite and nothing may depend on them |
| 3.5 | Campaign attribution and lead capture: the campaign screen over `PublishingService.attribution()`, signed form webhooks into W1, the CRM write behind its approval, where the CRM supports it |
| 3.6 | Reliability scenarios on real services: restart at each outbox point, failed publishing, revocation before and after handover, kill switch, duplicate prevention |

## 5. Qualification gates

Standing rules for every gate: `env -i` with an allowlist, `APPROVAL_SECRET` unset, throwaway homes and ports, no call to any publish path of the live publisher repository, no real social account, nothing leaves the machine, evidence outside the repository, a class stated honestly (`fixture-tested`, `real-service-tested`, never `production-verified` for a stand-in).

| Gate | Passes when |
|---|---|
| **G0** (this document) | inventory, register, plan and measurements written; copies of the non-private parts on a docs branch |
| **G1.1** | one pin set; a clean-venv install resolves; the pinned commit exists on the public repository; no tag that is not published |
| **G1.2** | the VibeXGen suite green; parity tests (same asset, same describe, same refusals through both doors); schema validation of every response; tenant isolation (another tenant gets 404); tamper test (an edited sidecar is refused); label tests (present, cropped, missing, overlaid) |
| **G1.3** | `docker compose --profile media up` builds locally and answers; compose invariants test; the image is not pushed anywhere |
| **G1.4** | the installed-style app starts with and without `AGENTIC_OS_W3_DIR` (unmounted state unchanged); the publication card shows the SHA-256 and the AI label state |
| **G1.5 (real isolated services)** | real VibeXGen operator with a real ffmpeg (an LGPL build or one with `drawtext`), a real Postiz at its pinned digest, a real isolated destination Postiz can publish to (the first task of 1.8 is to find one that needs no real social account; candidates are self-hosted providers Postiz supports, **not yet verified**), a real Twenty. Scenarios: generate (approved), export, propose, approve, draft and schedule; one changed byte after approval voids it; revocation; kill switch; SIGKILL at the three outbox points then restart; a timeout after acceptance (unknown outcome, reconcile); duplicate proposal; destination down (failed publishing); unlabelled AI file refused; a signed form post becomes a W1 lead with its campaign; the attribution read. Recorded as a new qualification record |
| **G2.1** | native lifecycle: kill -9 of the child, launcher crash (stdin EOF), double start, port in use, wrong secret, stale or foreign listener, handshake flood, version mismatch refused |
| **G2.2** | clean machines (macOS, Windows 11, Ubuntu): install, open VibeXGen, edit with a user-supplied ffmpeg, export, quit; no Docker present |
| **G2.3** | signed distribution dry run on all three OSes (never published): installer sizes recorded, the gate's VibeXGen entries decided, notices, SBOM and source archive checked against the build |
| **G3** | the cross-app scenarios of 3.1 to 3.6 on real services in the installed desktop; one run with the optional metered integrations absent |

## 6. Top risks

1. **The stack W3 stands on is unmerged** (637 commits, four open stacked PRs) and its pins do not resolve; the feature release is gated on landing it. Mitigation: WP1.0 first and a merge order owned by REL.
2. **Source offer.** The repository is private and most of its size is audit and operational material that is not product source; publishing it as it is would expose that. L-01.
3. **ffmpeg on the user's machine.** The most common Mac install cannot burn the label; first-run failures would look like product defects. Mitigation: the capability panel, a hard gate, guidance, and the LGPL investigation.
4. **The AI label is a claim, not a verification,** and the provenance file is mutable: a publishing workflow that trusts it inherits that. WP1.2, 1.3.
5. **The editor has no authentication and the operator listens on every interface** with approval replay memory per process. Both change before any native use (WP1.4, 2.1).
6. **Second-binary signing and a launcher change** during the qualification of 0.1.10 and its successors: release-file churn, re-issued signing authorization, entitlement questions. Mitigation: Phase 1 touches no signing file; Phase 2 starts in a REL-agreed window; decision D-3 offers the in-process alternative.
7. **A real destination for Postiz.** Postiz publishes only to connected social accounts; an isolated real service needs a destination that does not need a real account (unverified), and a scheduled post cannot be recalled by the product (`social.post.cancel` does not exist).
8. **Model licences.** The default research image model is non-commercial; the commercial candidates are unmeasured; hosted providers send prompts out. No model is bundled and none may be named a default (L-06).
9. **The article's claim.** The scene-graph editing result is not reproduced by anything in git; the first feature release must not advertise it (L-13). The mechanism exists on draft branches with a synthetic benchmark.
10. **Windows and Linux are unmeasured:** sizes, Media Foundation availability on N editions, antivirus behaviour of a PyInstaller onefile, SmartScreen reputation of a second executable, font availability. CI must record them before any size or support claim.

Others to track: onefile unpacking on locked-down machines; wheelhouse coupling if the core is mounted in-process (FastAPI 0.141.1 locked there, 0.165.0 here); AGPL network-use notice for a loopback-served UI (D-LIC-5 decided without counsel); platform AI-disclosure rules unread (L-14); the live publisher's unauthenticated `/publish` stays untouched and must stay unreachable from tests and the product.

## 7. Decisions the owner must make

| ID | Decision | Recommendation |
|---|---|---|
| D-1 | Phase 1 environment: the locally built `media` Compose profile (and no published image) | yes |
| D-2 | Native architecture: second launcher-managed sidecar (unified binary) | yes, as the owner scoped it |
| D-3 | ... or mount the core inside the existing sidecar (+0.5 MB, no new binary, weaker isolation, coupled releases) | consider only if size, signing scope or schedule dominate; decide before WP2.1 |
| D-4 | Source offer and which repository (L-01); product-source split of the VibeXGen repository | split first, then publish the product source |
| D-5 | The pin and the stack's merge order (L-02, WP1.0) | one exact commit, qualified together |
| D-6 | ffmpeg: user-supplied now, LGPL bundle later (L-04, L-05) | as stated |
| D-7 | Model posture and the About text (L-06) | none named, licence gate, provenance records the licence |
| D-8 | Default brand watermark off (L-10) | off |
| D-9 | Bundled font (L-12) | yes |
| D-10 | Which Postiz destination the isolated run uses once verified, and whether a provider sandbox account is ever used (owner-held credentials) | verify an account-free destination first |
| D-11 | Whether the first feature release claims any incremental scene editing (L-13) | no |
| D-12 | Licence of the `social-media` repository and of Story Runtime code if reused (L-11, L-13) | record before any copy |

## 8. Not done in Phase 0

No release branch, workflow, pin, signing file or worktree of the release agents was touched; nothing was signed, uploaded or released; the live publisher was read only; no model ran; no Windows machine was used; no Postiz or social service was contacted; the real-services harness was not run. The W3 tests were run in a throwaway worktree with three libraries installed without dependency resolution because of the unpublished pin.
