# VibeXGen in the next cross-platform rAIls Apps release: facts, three options, one recommendation

Status: **investigation and recommendation. Nothing in a release file was changed** (`deploy/launcher/`, `packaging/`, `tauri.conf.json`, versions, pins, signing and workflows are as they were). The only artefact is a proposed profile spec, [`vibexgen_app.proposed.yaml`](vibexgen_app.proposed.yaml), which is documentation, is not read by any build, and a test keeps it that way. The owner has not chosen; section 6 lists what the owner must decide. Sizes marked **estimate** were not measured: no PyInstaller, no network and no runner were used for this document.

Read with [W3.md](W3.md) (what the publishing workflow needs from VibeXGen) and `vx-vibexgen-app` `docs/DESKTOP.md`, `docs/FFMPEG.md`, `LICENSING.md`.

## 0. Acceptance requirement (owner, 2026-12-01)

VibeXGen must not be merely packaged as a standalone application. It must participate in actual cross-app workflows. This is the acceptance requirement for the VibeXGen item of the next major feature update (planned after desktop 0.1.9; no version number or date is promised).

Scope:

* Desktop availability on Windows, macOS and Linux (how it is delivered is the open owner decision in section 6; the requirement holds whichever option is chosen).
* Integration with the existing social-media repository and the VibeXGen implementation, by reusing structure.
* Cross-app content creation, publishing and customer acquisition workflows: a generated asset reaches a governed publishing step (W3) and a resulting lead reaches the lead workflow (W1) through the shared contracts and the outbound boundary.

Standing constraints that travel with the requirement:

* The social-media repository is the live publisher of an existing production channel. Reuse its structure only. Nothing in this work calls its publish paths, from tests or from the product, and no test may reach it.
* Publishing stays behind a person's approval, bound to the exact bytes of the asset (the W3 rule).
* Packaging alone does not satisfy the requirement. It is satisfied when a recorded run shows a VibeXGen-produced asset going through approval to a publishing step and its resulting lead through W1, with the qualification class stated honestly (fixture-tested until a real-service run exists).
* When a cross-app path involving VibeXGen has a real run, a record is added to the integration qualification manifest (`qualification/integrations/records/`, a new record with its own run, never an edit of an old one); the website reads only that manifest.

## 1. Facts

### 1.1 How `vx-vibexgen-app` builds today

| | Fact | Where |
|---|---|---|
| What is frozen | the **standalone editor** (`vibexgen.api:main`), loopback only, with its built UI (`ui/` Vite build into `src/vibexgen/web`, 0.5 MB) | `packaging/desktop/sidecar.py`, `vibexgen-sidecar.spec` |
| Tool | PyInstaller 6.22.3, CPython 3.12, Node 22 for the UI; layout is **onedir** (`COLLECT`), `console=True`; `hiddenimports` uvicorn and vibexgen submodules | `vibexgen-sidecar.spec`, `.github/workflows/desktop-sidecar.yml` |
| OSes | CI matrix `ubuntu-latest`, `macos-latest`, `windows-latest`; it freezes, runs `packaging/desktop/smoke.py` against the frozen result and checks the third-party notices can be generated; **it uploads and publishes nothing** | `desktop-sidecar.yml` |
| Excluded from the freeze | `imageio_ffmpeg` (a **GPL** ffmpeg build), `agentic_os` (the runtime; AGPL + Commons Clause), `pytest`, `PIL`, `tkinter`; `smoke.py` fails the build if any ffmpeg or ffprobe binary is inside | spec, `smoke.py` |
| ffmpeg | **not bundled.** `VIBEXGEN_FFMPEG`, else one shipped beside the sidecar, else the system's on `PATH`. Without one the editor opens and says what is missing; text on video, the brand mark and the AI label need a build with `drawtext` (the AI label is burned with it). The H.264 encoder is chosen at run time (libx264, else VideoToolbox, Media Foundation or OpenH264) | `docs/DESKTOP.md`, `docs/FFMPEG.md` |
| Licence | AGPL-3.0-or-later with the Commons Clause (`LICENSING.md`, owner decision); the repository is **private**; third-party notices come from `packaging/desktop/notices.py` | `LICENSING.md`, `docs/DESKTOP.md` |
| Runtime contract of the frozen editor | start `vibexgen-sidecar`; port `VIBEXGEN_PORT` (**fixed**, default 8765); ready when `GET /health` answers 200; data in `VIBEXGEN_HOME` (default `.vibexgen` in the person's home directory); stop by ending the process; models none bundled | `docs/DESKTOP.md`, `api.py` |
| What it is **not** | there is **no operator door** in the frozen sidecar. `visual.*` over `/invoke`, and `GET /assets/{id}/download` (a bearer token, the tenant header, only a finished export, only an AI-generated one with its label burned in, `X-Content-SHA256` on the response) live in `rails_app.py`, a separate entry point (`vibexgen-rails`) that needs the AGPL + Commons Clause runtime extra and refuses to start without an approval secret and an explicit permissions stance. It ships as `rails/Dockerfile` and `deploy/operator.Dockerfile` (a Debian ffmpeg, which is GPL: the Dockerfile says not to publish the image without meeting the GPL's terms) | `rails_app.py`, `rails/README.md`, `deploy/operator.Dockerfile` |
| Not done there | wiring into the desktop shell, signing, installers; "smoke-tested, not used through a desktop shell" | `docs/DESKTOP.md` |

**Consequence for W3.** The asset contract W3 reads (`describe` with sha256, label and lineage; `download` of exactly those bytes) is the **operator's**, not the editor's. The frozen editor has `/api/assets/{id}/download` and a plan API but no endpoint that returns an asset's AI lineage and label, and no tenant. So the frozen editor alone cannot feed the publishing workflow; the operator can.

### 1.2 How the rAIls Apps desktop is built and what it ships

| | Fact | Where |
|---|---|---|
| Shell | a Tauri launcher (`agentic-r0prime`, 10.0 MB on macOS) and **one** PyInstaller **onefile** sidecar (`redevops-sidecar`, 38.6 MB on macOS, the whole `agentic_os`); `externalBin` lists only `binaries/redevops-sidecar` | `deploy/launcher/src-tauri/tauri.conf.json`, `packaging/redevops-sidecar.spec`, the 0.1.6 macOS app (measured: app 48 MB, installer `.dmg` 41.4 MB) |
| Sizes of 0.1.6 | macOS `.dmg` 41.4 MB; Linux AppImage 123.8 MB (arm64) and 131.0 MB (amd64); `.deb` 49.8 and 55.3 MB; Windows `.msi` 334.9 MB and NSIS 337.4 MB (an offline WebView2 installer is part of it) | the signed 0.1.6 release artefacts |
| One server | the launcher holds **one** `Server` state; it starts the sidecar with `serve --exit-on-stdin-eof`, `PROJECTS_PORT=0`, `AGENTIC_OS_HANDOFF=stdout`, in its own process group (Windows: a Job Object), keeps the stdin pipe as a tether, reads one JSON hand-off line (port and a one-run secret), and **proves** the process with an HMAC handshake before opening anything; a listener it did not start is never adopted | `launch.rs`, `lifecycle.rs`, `capability.rs`, `main.rs` `start_native` |
| The launcher's window | CSP `default-src 'none'`, `connect-src ipc:`; the launcher talks only to its own sidecar on loopback and has no component downloader or updater | `tauri.conf.json`, `launch.rs`, `capability.rs` |
| What an "app" is in the suite | the Apps screen lists `INSTALLABLE_APPS` (a constant in `main.rs`), each a **Docker Compose profile** of `deploy/apps/compose.yml` (revenue, intelligence, **content** = Postiz and the content engine, finance, customer-success, security-compliance). Docker is opt-in ("No Docker required" for the native default); the launcher shows the section only if Docker is present and runs `docker compose --profile ... up -d` | `main.rs`, `deploy/apps/compose.yml`, `tests/test_apps_compose_profiles.py` |
| Other app mechanisms | `agentic_os/app_definitions` (`aos.app-definition/v1`: an application as **data**: the gateway capabilities it uses, its records, its views; no process, no code); `agentic_os/app_directory.py` (links to an application's own URL from an operator-written file, `AGENTIC_OS_APP_DIRECTORY`; it only produces links); `PROJECTS_APPS` (which connector apps the UI offers); `governed_writes/media.py` reaching VibeXGen and Postiz by URL and token (`VIBEXGEN_OPERATOR_URL`, `VIBEXGEN_CONTROL_TOKEN`, `VIBEXGEN_DOWNLOAD_TOKEN`, `POSTIZ_PUBLIC_API_URL`, `POSTIZ_API_KEY`) | those modules |
| Postiz | in the desktop it exists only as the `content` compose profile (image pinned by digest) or as the person's own instance; W3 works with either (a binding names the endpoint and the credential) | `compose.yml`, W3.md |
| Signing and notarization | macOS: Developer ID, inside-out (**sidecar** with `--options runtime` and the one entitlement `disable-library-validation`, then launcher, then bundle, then dmg), notarized; the script asserts **`Contents/MacOS` holds exactly two entries** (the launcher and the sidecar) and that no other executable, `.dylib` or `.so` is in the bundle; Windows: Jsign with Azure Artifact Signing over `agentic-r0prime.exe` and `redevops-sidecar.exe`, roles assigned by file name; Linux not signed; a release manifest signed by the owner's SSH key (`release-manifest.json.sig`), `SHA256SUMS`, an SBOM per OS | `packaging/signing/`, `docs/MACOS_ENTITLEMENTS.md`, `SIGNING-PROCEDURE-R0PRIME.md` |
| Gates | `packaging/distribution-gate.json` (D-LIC-1 .. 18, pins-03/04/08) must be DECIDED and signed for a distribution build; the About page slots, `check-sidecar-*`, hash-locked wheelhouse and lock files (`--require-hashes`), `tests/test_macos_entitlements.py` | `packaging/` |

## 2. The three options

"Joins the release" has to mean one of these. For each: size, signing and notarization impact, update path, licence and ffmpeg obligations, test plan.

### (a) A second sidecar, in the installers

VibeXGen's frozen sidecar becomes a second `externalBin`, started by the launcher.

* **What has to change.** Launcher (Rust): a second `Server`-like state, commands to start and stop it, `externalBin` entries per target triple; `launch.rs`/`capability.rs` already implement the lifecycle and the proof, and they would be used twice. VibeXGen: it does **not** meet the contract today. It binds a fixed port, not an OS-chosen one with a hand-off; has no `--exit-on-stdin-eof` tether; has no HMAC capability handshake; is **onedir** where `externalBin` takes one executable (onefile or a resources directory with its own path logic); and is a console program. Those changes are in `vx-vibexgen-app`. It also lacks the operator door W3 needs (section 1.1): either `rails_app` is frozen in too (it imports the AGPL + Commons Clause runtime extra, so `agentic_os` comes in, which the spec excludes today) or the editor gets a `describe` endpoint.
* **Size.** **Estimate** 20 to 30 MB per OS as a onefile for the editor alone (dependency closure of FastAPI, uvicorn, pydantic and httpx is 15.7 MB installed here; CPython and the editor UI add to it; the existing sidecar is 38.6 MB with all of `agentic_os`). Adding the operator and the runtime extra would add most of `agentic_os` again. Not measured; the existing `desktop-sidecar` CI job would give the real number.
* **Signing, notarization.** One more Mach-O and one more `.exe` to sign with the same policy. The macOS script's "exactly two entries in `Contents/MacOS`" and "no other executable" assertions, the Windows role-by-file-name table, the authorization scope file (which pins the script's hash) and `tests/test_macos_entitlements.py` all change, so the signing authorization is re-issued; the sidecar entitlement question (`disable-library-validation`, with its exit criteria in `docs/MACOS_ENTITLEMENTS.md`) is asked again for the new binary.
* **Update path.** Only with the whole application release; a VibeXGen fix needs a new desktop release.
* **Licence and ffmpeg.** The object code is AGPL + Commons Clause: AGPL section 6 needs a source offer, and the VibeXGen repository is **private**, so D-LIC-12 and pins-03/04 (the exact commit must exist publicly) are re-opened for it; third-party notices, the SBOM and hash-locked dependency files are added for its packages; D-LIC-3 (the Commons Clause in one distribution with other licences), D-LIC-6 and D-LIC-17 are re-read. ffmpeg stays out of the bundle (the posture the spec already has): the person must install one, which makes the first run of every export a setup task. Shipping an LGPL build means the obligations of `docs/FFMPEG.md` (source offer for that exact binary, notices, replaceability) and a separate patent question for H.264/AAC.
* **Test plan.** `desktop-sidecar` CI on the three OSes; the launcher's lifecycle tests for the second child (kill, crash, stdin EOF, Job Object); `check-sidecar-lifecycle`-style test for the VibeXGen binary; Windows VM acceptance for the second child; entitlement and signing dry runs; an install-to-publish run of W3 against a simulated Postiz with the frozen binary.

### (b) A separately installed app, registered by what already registers apps

VibeXGen is installed on its own and the suite reaches it by URL and token.

* **What exists.** `governed_writes/media.py` already does this (`VIBEXGEN_OPERATOR_URL` and the two tokens); `app_directory` produces an "Open App" link to a URL an operator writes; an `aos.app-definition/v1` is data and can declare which gateway capabilities an application of the person's uses, but it starts nothing and locates nothing.
* **What is missing.** An *installer* for VibeXGen: the frozen editor is a console program with no window, no updater and no installer (`docs/DESKTOP.md`: "not done"). Without one, "separately installed" means a developer-style install (a zip of the frozen directory, or `pip install`), which is not a cross-platform release. The operator door is not in that build either.
* **Size.** Desktop installers: unchanged. VibeXGen's own artefact: the frozen onedir, **estimate** 40 to 70 MB uncompressed per OS.
* **Signing.** Nothing changes for the desktop. VibeXGen would need its own Developer ID signing and notarization (a bare executable in a zip is quarantined and Gatekeeper-checked), its own Windows signature and SmartScreen reputation, its own release process and manifest.
* **Update path.** Independent of the desktop release (its own cadence); nothing checks that the two versions agree.
* **Licence and ffmpeg.** The same source-offer and notices questions as (a), for a second distribution; ffmpeg per VibeXGen's own installer decision.
* **Test plan.** `desktop-sidecar` CI as it is; an acceptance test of a person installing both and linking them; W3's cross-app test against a real running instance.

### (c) A component the launcher manages

An optional component, off by default, which the person turns on from the launcher and the launcher starts, stops and reports.

* **What exists.** This **is** the launcher's own mechanism for apps today: `INSTALLABLE_APPS` and the Compose profiles of `deploy/apps/compose.yml` (a checkbox, `docker compose --profile ... up -d`, status read from the running services), with images pinned and released through the OCI workflows (cosign, SBOM, attestation). Postiz, which W3 needs, is already in the `content` profile. VibeXGen's **operator** image already has Dockerfiles. A native (non-Docker) managed component would also be "managed by the launcher", but it would need either (a)'s launcher changes or a downloader and a signed component manifest the launcher does not have (it has no network access beyond loopback to its sidecar), so it is (a) or a new subsystem, not a variant of this one.
* **What has to change.** A `media` profile in `deploy/apps/compose.yml` (the proposed spec has it; `tests/test_apps_compose_profiles.py` states the rule a new agent must keep), one entry in `INSTALLABLE_APPS` and in `agent_service_name` (constants in `main.rs`), a port published on loopback only (the native sidecar is outside the compose network; Postiz is published on 4200 the same way), an image published for the operator (see ffmpeg below), the operator's three secrets generated by `bootstrap-secrets` the way the Postiz and Twenty secrets already are, and `tests/test_apps_compose_profiles.py`'s invariants. The frozen editor is not part of it.
* **Size.** The installers: **no change** (one constant). The image is pulled on demand; **estimate** 300 to 600 MB with Python, ffmpeg and fonts (not measured).
* **Signing, notarization.** No new binary in any installer; the launcher binary changes by the constant, so it is re-signed with the release as it would be anyway. The image is signed with cosign by the OCI release workflow, as the other apps' images are.
* **Update path.** An image tag (`APPS_TAG`), independent of the desktop release, with the compose file pinning what a given desktop release was tested with.
* **Licence and ffmpeg.** The image is a **publication** of AGPL + Commons Clause code (the source offer, a private repository: the same decision as (a)) and, if it carries Debian's ffmpeg, of a **GPL** binary: the current Dockerfile says it must not be published without meeting the GPL. So the image either carries an LGPL ffmpeg with the obligations above, or carries none and the person mounts one (`VIBEXGEN_FFMPEG`); this is D8b, and (c) cannot ship before it is answered. The operator needs the AGPL + Commons Clause runtime extra pinned to a commit; that is already how the Dockerfile builds it.
* **Test plan.** `test_apps_compose_profiles.py` with the new profile; the image build and its self-check (the Dockerfile verifies the font and `drawtext`); the OCI release workflow in dry-run; a compose run on the three OSes with Docker Desktop or Engine (Windows and macOS need Docker Desktop, which is the suite's existing limit); W3's cross-app test against the running operator and a Postiz in the `content` profile.

## 3. Comparison

| | (a) second sidecar | (b) separate install | (c) launcher-managed profile |
|---|---|---|---|
| Launcher (Rust) change | yes: a second child, commands, `externalBin` | none | one constant |
| New binary to sign | one per OS | none in the desktop; its own for VibeXGen | none (an image, cosign) |
| Signing script / authorization re-issued | yes | no (for the desktop) | no (launcher re-signed with the release) |
| Installer size | + **~20 to 30 MB** (estimate) | + 0 | + 0 |
| Works without Docker | yes (editor only; no operator door unless more is frozen in) | yes, but needs a VibeXGen installer that does not exist | **no**, as every app of the suite today |
| Update | with the desktop release | independent, unchecked | an image tag |
| Gives W3 the asset contract | only with more work (operator frozen in, or a `describe` route) | only with the operator | yes (the operator image) |
| Source-offer / private repository | needed | needed | needed |
| ffmpeg | person-supplied, or an LGPL build with obligations | the same | the image decides (D8b) |
| Touches release files | many | none | few (compose file, one constant) |

## 4. Recommendation: (c), the launcher-managed profile, with the operator

Recommended: **(c), as a `media` Compose profile of the Apps screen carrying the VibeXGen operator image.**

1. It is how every other app of the suite already joins a release, and Postiz, which W3 cannot run without, is already there. A person who turns on "content" can turn on "media" and the two meet on the compose network.
2. It is the only option that gives W3 the contract it reads (the operator's `describe`/`download`, with the tenant, the label and the SHA-256) without freezing `agentic_os` into a second binary.
3. It adds no binary to the installers, so the macOS script's two-entry assertion, the Windows role table, the entitlement decision, the sidecar lifecycle tests and the signing authorization stay as they are; the release in progress is not disturbed.
4. Its update path is an image tag, so a VibeXGen fix does not wait for a desktop release.
5. Its cost is real and should be said plainly: it needs Docker, like the rest of the Apps screen, so **VibeXGen's editor is not in this release's native installers**. If the owner wants the editor itself in the installers with no Docker, only (a) does that, at the cost of the launcher and signing work above; (c) does not preclude (a) later.

If the cut date arrives before the ffmpeg and source-offer decisions, the fallback that needs no release file is (b) in its developer form: VibeXGen's own `desktop-sidecar` artefact for people who want the editor, and `VIBEXGEN_OPERATOR_URL` for those who run the operator themselves, documented, unsigned by this release.

## 5. What a prototype shows, and what it does not

[`vibexgen_app.proposed.yaml`](vibexgen_app.proposed.yaml) is the `media` profile as it would be written: the service, the environment contract (the operator's own refusals to start without an approval secret and a stated permissions stance), the volume, the secrets, the `INSTALLABLE_APPS` entry, and the open points as `owner_decision` fields. It carries no digest, no image tag and no claim; `applied: false`. `tests/test_w3_rules.py::test_the_proposed_vibexgen_profile_is_documentation_and_is_not_in_the_compose_file` keeps it from being mistaken for a real profile (the compose file does not contain it and the spec says it is a proposal). It was not run: no container was started.

## 6. Owner decisions needed

1. **Which option** (this document recommends (c)), and **which release** (the open D13).
2. **ffmpeg posture (D8b):** none in the artefact (the person supplies one; a first-run task and a weaker product), or an LGPL build with its obligations (source offer for the exact binary, notices, replaceability, and the H.264/AAC patent question for counsel), or a remote/hosted ffmpeg. The Debian-ffmpeg image cannot be published as it is.
3. **Source offer for a private repository.** VibeXGen is AGPL-3.0-or-later with the Commons Clause and the repository is private; distributing object code needs the corresponding source offered (D-LIC-12 and pins-03/04 for the new repository's commit). Publish the repository, or decide otherwise with counsel. The same question applies to the `social-media` repository (no licence file at all) if its publishers are ever shipped.
4. **The runtime extra.** The operator imports `agentic_os` (AGPL + Commons Clause) pinned to a commit; whether a release image may carry that, and which commit, is part of the same licence reading (D-LIC-3).
5. **Docker as a requirement for VibeXGen** (c), versus a native editor (a) later; and whether the editor ships first without governed publishing.
6. **Model licences.** No model is bundled; any model a person connects has its own licence (`docs/IMAGE_MODELS.md`). Whether the About page says so is a legal-text decision (D-LIC-10 style).
7. **Per-OS support statement for ffmpeg encoders:** VideoToolbox on macOS, Media Foundation on Windows, OpenH264 or libx264 on Linux; what the release promises on each.
8. **If (a) is chosen:** the entitlement for the new binary (the provisional decision 4 and its exit criteria), a new signing authorization scope, and who changes the launcher.

## 7. Not done

No packaging, launcher, signing, workflow, pin, version or compose change. No PyInstaller run, so no size is measured except the 0.1.6 installers and the macOS sidecar (read from the signed 0.1.6 artefacts). No container started; the operator image and the compose profile were not built. Windows behaviour of any option was not examined beyond the files cited.
