# Mac App Store path: requirements, conflicts, architecture changes (DRAFT, preparation only)

Status: research and drafts. Nothing here was submitted, signed with a production identity, or built into a release.
Developer ID signing and notarization for the direct DMG are owned by the MACOS workstream runbook
(`packaging/signing/SIGNING-PROCEDURE-R0PRIME.md` and the MACOS report); this document covers only the Mac App Store (MAS).
Baseline: `rc3/finalfix` at e2f2fa9; every statement about the code is about that tree.
Sources were fetched on 2026-11-05; see section 9 for what could and could not be read.
Licence wording used throughout: source-available (family licence: AGPL-3.0-or-later with the Commons Clause).

## 1. Verdict

The current product cannot be submitted to the Mac App Store as it is. A reduced "MAS flavour" is technically plausible, but it
needs a nested-code re-packaging of the sidecar, removal of three features, a new way to open the browser, and a container-aware
data layout, and the review outcome stays uncertain because of two App Review guidelines (2.4.5 and 2.5.2, section 4).

* Feasibility: possible as a capability-reduced flavour; not possible as the full product.
* Effort estimate (judgement, not measured; one engineer who knows the code): about 4 to 8 weeks of engineering for the flavour
  and the signing pipeline, plus an unpredictable App Review calendar (assume at least one rejection cycle, 1 to 3 weeks).
  Breakdown in section 6.
* Nothing was proven on a sandboxed run: the experiment in section 7 only shows that the draft entitlements parse and attach.
* Recommendation: ship macOS through Developer ID + notarization (direct DMG) first; treat MAS as a separate product decision
  (owner decisions D-MAS-1 to D-MAS-4, section 8).

## 2. What the Mac App Store requires (from the sources)

| Requirement | Source and state |
|---|---|
| Apps must be sandboxed and follow the macOS File System guidance | Guideline 2.4.5(i), quoted: "They must be appropriately sandboxed, and follow macOS File System Documentation." (fetched, readable) |
| Packaged and submitted with Xcode-provided technologies, "self-contained, single app installation bundles", no third-party installers, "cannot install code or resources in shared locations" | Guideline 2.4.5(ii) (fetched) |
| No auto-launch without consent; no spawning of processes that keep running after the user quits | Guideline 2.4.5(iii) (fetched) |
| No download or install of "standalone apps, kexts, additional code, or resources to add functionality or significantly change the app from what we see during the review process" | Guideline 2.4.5(iv) (fetched) |
| "may not read or write data outside the designated container area, nor may they download, install, or execute code which introduces or changes features or functionality of the app" | Guideline 2.5.2 (fetched) |
| Privacy policy link in App Store Connect and in the app; consent for data collection | Guideline 5.1.1(i), (ii) (fetched) |
| `com.apple.security.app-sandbox` on every executable | Tauri App Store guide ("App Sandbox is required"); Apple DTS: "every nested executable must be signed with at least one entitlement because all App Store executables must be sandboxed" (forum thread 733942, fetched) |
| Signing identities | Apple certificates overview (fetched): "Mac App Distribution" or "Apple Distribution" signs the app for the Mac App Store; "Mac Installer Distribution" signs the installer package submitted to the Mac App Store. "Developer ID Application/Installer" are for outside the store only. The older names "3rd Party Mac Developer Application/Installer" were not on that page (not verified here). |
| Package | A signed `.pkg` built with `productbuild`; Tauri guide: `xcrun productbuild --sign "<identity>" --component "<App>.app" /Applications "<App>.pkg"` (fetched). The command shape was exercised unsigned in section 7. |
| Provisioning profile | A "Mac App Store Connect" profile embedded as `Contents/embedded.provisionprofile` (Tauri guide: `bundle.macOS.files`). Apple DTS (thread 733942): a Mac app needs a profile only if it uses restricted entitlements, but TestFlight requires one, and the entitlements file then needs `com.apple.application-identifier` and `com.apple.developer.team-identifier`; the entitlements file must go on the main app only; "Nested libraries (frameworks, dylibs): Never add entitlements to them"; nested executables need at least one entitlement; a nested executable with only `app-sandbox` and `inherit` needs no profile. |
| Upload | Transporter, Xcode, `xcrun altool --upload-app -t macos`, or the App Store Connect API (Apple "Upload builds" page, fetched). The Tauri guide uses `altool` with an API key. |
| Export compliance | `ITSAppUsesNonExemptEncryption` must be declared (Tauri guide). The value is an owner/counsel determination (the product uses TLS, HMAC-SHA256 and the `cryptography` wheel). |
| Hardened runtime and library validation | Hardened runtime is what notarization needs for Developer ID; for the MAS the sandbox is the mandatory control. The source for `disable-library-validation` itself (Apple documentation page) was JavaScript-rendered and could not be read; the statement that Apple restricts it for MAS apps was NOT verified. The draft avoids it, because (a) the brief forbids relying on it and (b) it is not needed once every Mach-O is signed with one identity. |

## 3. Where the application conflicts with the sandbox

Evidence is the source at e2f2fa9. "Expected" means derived from how the sandbox behaves, not observed (no sandboxed run was possible).

| # | Feature (file) | Conflict | Consequence |
|---|---|---|---|
| C1 | Docker control: `docker_available`, `advanced_docker_up/down/purge` run `docker` and `docker compose` in `bundle_dir()` (`deploy/launcher/src-tauri/src/main.rs`, lines 195-222); the capability file grants them (`capabilities/default.json`); `DockerDeployer` and posture probes call `docker`/`podman` (`agentic_os/mission/installer.py`, `device_posture.py`) | The sandbox does not give access to the Docker socket and its CLI home, and 2.4.5(ii)/2.5.2 forbid depending on and driving shared-location code. Expected: the commands fail. Also `bundle_dir()` defaults to `../sidekick-devops`, a path outside the bundle. | Remove the feature in the MAS flavour (compile it out, and remove the four `allow-*docker*` permissions from the flavour's capability file). |
| C2 | Opening the UI: `open_in_browser` runs `open <file>` on a 0600 redirect page in the app cache dir (`main.rs` `open_ui`, `opener.rs`) | (a) The redirect file lives in the app's container; the user's browser is a different process and, if sandboxed itself, cannot read another app's container. (b) Spawning `/usr/bin/open` from a sandboxed process is not verified to be allowed; expected to depend on the profile. | Replace by LaunchServices (`NSWorkspace openURL:`) with the `http://127.0.0.1:<port>/#lc=<code>` URL. This removes the argv exposure that SR-01 designed the file redirect for (LaunchServices does not put the URL on a process command line), but it is a security-reviewed design change: re-review SR-01. Adding a Tauri opener plugin or any native call changes `capabilities/default.json` and Cargo.lock: owner decision, not applied. |
| C3 | Local server: the sidecar binds `127.0.0.1:<OS port>` (`launch.rs` `PROJECTS_PORT=0`), the launcher connects with raw TCP for the HMAC handshake, the user's browser then connects | Needs `network.server` (listen) and `network.client` (connect). Note: the UI is shown in the user's browser, not in the Tauri webview (`main.rs` comment: "the sidecar origin is never loaded into this webview"; the webview CSP has no http source). So no webview network entitlement beyond the above is implied. | Entitlements E2, E3. App Review may ask why a sandboxed app listens on a port; the answer (loopback only, per-launch secret, `docs/LOCAL_API_SECURITY.md`) must be in the review notes. |
| C4 | Sidecar is a PyInstaller ONEFILE binary that unpacks six Mach-O files plus data into `$TMPDIR/_MEIxxxx` at every start and `dlopen`s them (`packaging/macos/sidecar.entitlements.plist` comment; `packaging/redevops-sidecar.spec` builds one `EXE`, no `COLLECT`) | Code is created at run time outside the signed bundle (against "self-contained" 2.4.5(ii)/2.5.2 in spirit), and the libraries are ad-hoc signed. The Developer ID build needs `disable-library-validation` for exactly this reason. | Re-package as onedir inside the bundle, every Mach-O signed with the one MAS identity (section 5). |
| C5 | Arbitrary paths: state in `~/.redevops/secrets` (`mission/onboarding.py`), `~/.agentic-os/trusted-sources` (`mission/trust.py`), `.agentic-os` relative to cwd (`control_plane.py`, `cli.py`) | In a sandbox `~` is the container (`~/Library/Containers/<id>/Data`), so these relocate and stay inside the container without code change. Anything that expects a path in the real home (for example reading a user project directory, a tool in the user's `$PATH`) fails. | Audit every filesystem and `$PATH` assumption; for user-chosen folders use `files.user-selected.*` with security-scoped bookmarks (owner decision, only if the feature is wanted). Migration: a user of the direct build has data in the real home; the MAS build cannot read it (2.5.2). |
| C6 | Downloading and executing code: `agentic_os/mission/pair_real.py` (`curl -fsSL https://ollama.com/install.sh \| sh`, `installer -pkg ... -target /`, `sudo apt install`, `ollama pull`), `integrations/libreoffice_app.py`, `mission/membrane.py` (spawns `sys.executable -c` with rlimits) | Directly in the scope of 2.4.5(iv) and 2.5.2. Whether `serve` reaches the PAIR/Ollama installer from the frozen sidecar was not traced; the code exists in the frozen archive (collect_submodules of `agentic_os`). | Disable these modules in the flavour (build-time switch, not a runtime flag), and describe the mission feature set honestly in review notes. The agent "mission" model that calls connectors is not by itself code download, but expect questions. |
| C7 | Auto-start and lingering processes | None found in the launcher: the sidecar dies with the launcher (`--exit-on-stdin-eof` tether, process group). 2.4.5(iii) is therefore expected to be satisfied. | Keep; mention in review notes. |
| C8 | Minimum functionality | The launcher window is a small control panel (560x640) that starts a service and opens a browser. Guideline 4.2 (minimum functionality) was not extracted in this work (fetched text covered 2.4.x, 2.5.2, 5.1.1 only). | Risk flagged, not assessed. |
| C9 | Single-instance and ports | `legacy_listener_warning` probes a fixed legacy port (`launch.rs LEGACY_PORT`): a loopback connect, allowed with `network.client`. | None. |

## 4. App Review risk that no engineering removes

* 2.5.2 says apps "may not ... download, install, or execute code which introduces or changes features or functionality". A governed
  agent platform whose purpose is running missions against connectors and local models is close to that line. Reviewers decide.
* 2.4.5(ii) (self-contained, no code in shared locations) conflicts with any feature that installs Ollama, Docker, or a model runtime.
* The product's UI lives in the browser; a reviewer testing only the Tauri window sees a control panel (C8).

## 5. Entitlements a MAS build would need (EXACT list; all are OWNER DECISIONS, none applied)

Superseded by section 13 (milestone M4): the files below are final and used by the Store build, under the names
`app.entitlements.plist`, `sidecar.entitlements.plist` and `Info.plist.additions.plist`. This section keeps the original proposal.

Main executable (`packaging/stores/macos-mas/app.entitlements.DRAFT.plist`):

| Id | Key | Value | Why | Owner decision |
|---|---|---|---|---|
| E1 | `com.apple.security.app-sandbox` | true | mandatory for the Mac App Store | D-MAS-1 (whether to pursue MAS at all) |
| E2 | `com.apple.security.network.client` | true | launcher handshake to 127.0.0.1; outbound calls of the inheriting sidecar (model providers, connectors) | D-MAS-2 |
| E3 | `com.apple.security.network.server` | true | the sidecar listens on 127.0.0.1 | D-MAS-2 |
| E4 | `com.apple.application-identifier` | `TEAMID.<bundle id>` | needed with a provisioning profile; TEAMID is a placeholder | D-MAS-3 (account, App ID, bundle id) |
| E5 | `com.apple.developer.team-identifier` | `TEAMID` | same | D-MAS-3 |

Nested executable (`helper.entitlements.DRAFT.plist`, the sidecar): `com.apple.security.app-sandbox` = true and
`com.apple.security.inherit` = true, and nothing else (Apple DTS, thread 733942 and 798947). Nested libraries: no entitlements at all.

Not proposed, and why: `com.apple.security.cs.disable-library-validation` (not needed after the onedir re-packaging),
`cs.allow-jit` and `cs.allow-unsigned-executable-memory` (the Developer ID matrix in `packaging/macos/sidecar.entitlements.plist`
found them unnecessary), `files.user-selected.*` (only if a folder chooser is built), any `temporary-exception.*` (review
scrutiny), `files.downloads.*`, `application-groups`, keychain groups (unused).

The existing Developer ID file `packaging/macos/sidecar.entitlements.plist` (`disable-library-validation`) is the opposite
approach and must not be reused for a MAS build; it is untouched by this work.

Info.plist keys: `packaging/stores/macos-mas/Info.plist.additions.DRAFT.plist` (category, minimum system version, copyright;
`ITSAppUsesNonExemptEncryption` is left out because its value is a legal determination: D-MAS-4).

## 6. Required architecture changes and effort (judgement estimates)

| Step | Change | Estimate |
|---|---|---|
| A1 | Sidecar to PyInstaller onedir (`COLLECT`, `contents_directory` set), staged into the bundle as nested code. The Tauri `externalBin` mechanism places one file beside the main binary (Tauri sidecar docs); a directory needs `bundle.macOS.files` or a post-build copy into `Contents/MacOS` or `Contents/Frameworks` (the Apple location rule for nested executables was not verified; Apple DTS shows a helper in `Contents/MacOS`). `build-sidecar.sh`, `stage-sidecar.sh`, the SBOM and the reproducibility checks all assume one file. Built as `SIDECAR_LAYOUT=onedir` (section 10). | 1 to 2 weeks |
| A2 | Sign inside-out: every Mach-O (libpython, `_duckdb`, `cryptography`, `pydantic_core`, `_cffi_backend`, `yaml`, ...) with the MAS identity and NO entitlements; the sidecar with helper entitlements; the app with app entitlements; embed the profile. PyInstaller's ad-hoc/`--deep` signing must be replaced by an explicit script. | 1 week |
| A3 | Flavour switch: compile out Docker commands and capability permissions, PAIR/Ollama installers, membrane and LibreOffice integration, plus an honest feature list for the store listing | 1 to 2 weeks |
| A4 | Native opener via LaunchServices, SR-01 re-review, tests | about 1 week |
| A5 | Container-aware data layout and a path/`$PATH` audit; define what happens to existing direct-build data | about 1 week |
| A6 | MAS pipeline: `productbuild` with the Mac Installer Distribution identity, profile, Transporter/altool upload, sandbox smoke test (`codesign -d --entitlements`, run under sandbox, Console log for `deny` lines) | about 1 week |
| A7 | App Review iterations, privacy policy, export compliance, screenshots, age rating | calendar 1 to 3 weeks, owner-driven |

Total: roughly 4 to 8 engineering weeks plus review time. The estimate does not include the licence decisions in
`packaging/distribution-gate.json` (section 8).

PyInstaller facts used (PyInstaller documentation, fetched): on macOS it ad-hoc re-signs collected binaries by default;
`codesign_identity` and `entitlements_file` are EXE options; with a real identity it enables the hardened runtime; onedir runs as a
single process while onefile has a parent launcher plus a child.

## 7. Check performed: do the draft entitlements parse and attach?

Throwaway experiment, ad-hoc identity only (`-s -`), in `$S/rel/stores-exp` (scratch, not in the repository):

* a fake bundle `T.app` made of two copies of `/usr/bin/true` (never executed), a minimal `Info.plist`;
* `codesign -s - -f --entitlements helper.entitlements.DRAFT.plist T.app/Contents/MacOS/redevops-sidecar`, then
  `codesign -s - -f --entitlements app.entitlements.DRAFT.plist T.app` (host: macOS 27.0.1 arm64);
* `codesign --verify --strict --verbose=2 T.app`: "valid on disk", "satisfies its Designated Requirement";
* `codesign -d --entitlements - --xml` on both showed exactly the five app keys and the two helper keys (read back through `plutil -p`);
* `productbuild --component T.app /Applications T-unsigned.pkg` succeeded unsigned (`pkgutil --check-signature`: no signature); the pkg was deleted.
* `plutil -lint` reports OK for all three draft plists.

What this does NOT show: that the sandbox accepts the entitlements at run time (an ad-hoc signed sandboxed bundle was not
launched), that App Store Connect validation passes (needs a real profile and identity: not touched), or that the PyInstaller
onedir layout signs and loads. The production identity, the `redevops` notarytool profile and the keychain were not used.

## 8. Owner decisions (none applied)

| Id | Decision | Default recommendation |
|---|---|---|
| D-MAS-1 | Pursue the Mac App Store at all, with a reduced flavour and no Docker/Ollama installer features? | No for the first release; Developer ID DMG first |
| D-MAS-2 | Accept the loopback entitlements E2/E3 and the review-notes explanation | Only together with D-MAS-1 |
| D-MAS-3 | Account, App ID/bundle id (reuse `io.redevops.agentic-apps.r0prime` or register a new one), MAS certificates and profile; who holds them. Never use the Developer ID identity for this. | Owner action in the Apple Developer account |
| D-MAS-4 | Export-compliance answer (`ITSAppUsesNonExemptEncryption`) | Owner and counsel |
| D-MAS-5 | Any widening of `capabilities/default.json` or Cargo.lock for a native opener (C2) | Only after SR-01 re-review |
| D-MAS-6 | Licence questions before ANY store distribution: `packaging/distribution-gate.json` lists 21 OPEN decisions (18 of them block distribution) (including D-LIC-1 wording and copyright holder, D-LIC-3 Commons Clause with other-licence code, D-LIC-5 AGPL section 13 for a loopback UI, D-LIC-10 acceptance pages, D-LIC-18 objc2 derived from Apple SDKs). The App Store EULA and the family licence interaction is a legal question this document does not answer. | Counsel |

## 9. Sources and what could not be verified

Fetched 2026-11-05 unless stated.

* App Review Guidelines (readable): https://developer.apple.com/app-store/review/guidelines/ (2.4.5, 2.5.2, 5.1.1 quoted; the page was truncated after 5.2.5, so 4.2 was not read).
* Certificates overview (readable): https://developer.apple.com/help/account/create-certificates/certificates-overview
* Upload builds (readable): https://developer.apple.com/help/app-store-connect/manage-builds/upload-builds
* Apple DTS, provisioning profiles and nested code (readable): https://developer.apple.com/forums/thread/733942
* Apple DTS thread, embedding a tool in a sandboxed app (readable): https://developer.apple.com/forums/thread/798947 (it links "Embedding a helper tool in a sandboxed app").
* Tauri macOS App Store guide (readable): https://v2.tauri.app/distribute/app-store/ ; Tauri sidecar guide: https://v2.tauri.app/develop/sidecar/
* PyInstaller feature notes (macOS): https://pyinstaller.org/en/stable/feature-notes.html
* NOT readable (JavaScript-rendered, the fetch returned only the title; any statement attributed to them in tools' replies was NOT used as evidence):
  https://developer.apple.com/documentation/security/app_sandbox ,
  https://developer.apple.com/documentation/xcode/configuring-the-macos-app-sandbox ,
  https://developer.apple.com/documentation/xcode/embedding-a-helper-tool-in-a-sandboxed-app ,
  https://developer.apple.com/documentation/bundleresources/entitlements/com.apple.security.cs.disable-library-validation ,
  https://developer.apple.com/library/archive/documentation/Security/Conceptual/AppSandboxDesignGuide/AppSandboxInDepth/AppSandboxInDepth.html .
  Consequently the following are UNVERIFIED against Apple documentation: the exact semantics of `com.apple.security.inherit` for a child started with posix_spawn, `network.server` being sufficient for a loopback listener, whether `/usr/bin/open` may be executed from the sandbox, the permitted bundle locations for nested helpers, and Apple's position on `disable-library-validation` in MAS apps. They need a sandboxed trial run with a real MAS-profile build before any commitment.

## 10. Onedir sidecar (milestone M1)

The Mac App Store flavour freezes the sidecar as a PyInstaller **onedir** build. Every other build (Developer ID DMG, Windows,
Linux, snap) keeps the onefile executable; nothing below changes it.

**Why.** Inside the App Sandbox the onefile bootloader is refused its SysV sync semaphore (`[PYI-30107:ERROR] Failed to initialize
sync semaphore!`, `semctl: Operation not permitted`) and exits before Python starts. Onefile also unpacks its libraries to
`$TMPDIR/_MEIxxxx` at every start, outside the signed bundle (Guidelines 2.4.5(ii), 2.5.2). A onedir build has no parent/child
pair, no semaphore and no unpacking.

**Selecting it.** `SIDECAR_LAYOUT=onedir` (unset or `onefile` is the default). It is read by `packaging/redevops-sidecar.spec`,
`build-sidecar.sh`, `stage-sidecar.sh`, `build-launcher.sh`, `build-sbom.sh` and `verify-reproducible.sh`. The Analysis (hidden
imports, excludes, data) is the same object in both layouts, so the two flavours freeze the same code.

| Step | Output (onedir) |
|---|---|
| `build-sidecar.sh` | `packaging/dist/onedir/redevops-sidecar/{redevops-sidecar, sidecar-runtime/}` (COLLECT; `contents_directory="sidecar-runtime"` is used when the executable runs outside an .app, e.g. the build smoke test) and, on macOS, `packaging/dist/onedir/redevops-sidecar.app` (BUNDLE; only its layout is used) |
| `stage-sidecar.sh` | the COLLECT executable as the Tauri `externalBin` (`binaries/redevops-sidecar-<triple>`), plus `deploy/launcher/src-tauri/sidecar-onedir/{Frameworks,Resources}` copied from the BUNDLE with symlinks preserved |
| `build-launcher.sh` | unchanged build; checks that the staged externalBin is the onedir executable |
| `packaging/macos/embed-onedir-sidecar.sh <App.app>` | post-bundle step: merges `Frameworks` and `Resources` into the launcher .app |
| `packaging/macos/macho_sign_order.py <App.app>` | the Mach-O files in inside-out signing order, with their role (library, nested executable, main) |
| `build-sbom.sh` | reads the onedir directory as one archive: the executable's PKG (PYZ, entry scripts) plus every file of the contents directory, under the names a onefile PKG gives them |
| `verify-reproducible.sh` / `tools/compare_builds.py` | compares the onedir tree file by file (symlinks by target) and the executable's archive entry by entry |

**Layout in the .app (decision).**

```
Contents/MacOS/agentic-r0prime          launcher (main executable)
Contents/MacOS/redevops-sidecar         onedir bootloader + PKG (PYZ, scripts); nested executable
Contents/Frameworks/                    libpython3.12.dylib and every Python extension module (*.so), plus relative
                                        symlinks to the data directories in Resources
Contents/Resources/                     base_library.zip, agentic_os/ (UI), certifi/, *.dist-info/, Licenses/, plus
                                        relative symlinks back to the libraries in Frameworks
```

* The executable stays where Tauri's `externalBin` puts it and where the launcher looks for it (beside itself), so the launcher
  code does not change.
* The PyInstaller bootloader (6.22.3, `pyi_main.c`) treats an executable whose directory ends in `.app/Contents/MacOS` as part
  of an app bundle and uses `Contents/Frameworks` as its home (`sys._MEIPASS`), ignoring `contents_directory`. The layout is
  therefore fixed by the bootloader, and it is the one PyInstaller's own `BUNDLE` writes.
* Apple's nested-code rule: code in `Contents/MacOS` or `Contents/Frameworks`, data in `Contents/Resources`. Data files in a code
  directory would carry their signature in extended attributes, which do not survive every transport. PyInstaller's `BUNDLE` puts
  each file on the correct side and cross-links it with a relative symlink. It also renames dotted directories in `Frameworks`,
  because `codesign` treats them as bundles. This build needs no such renaming: every dotted name in `Frameworks` is a symlink.
* The .app is signed inside-out without `--deep`. That means libraries first, with no entitlements; then
  `Contents/MacOS/redevops-sidecar` with `app-sandbox` + `inherit`; then the bundle with the app entitlements.
  `macho_sign_order.py` lists the files. With one signing identity for every file, `disable-library-validation` is not needed.

**Why a post-bundle step rather than `bundle.macOS.files`.** Both can carry the tree: the Tauri bundler's directory copy keeps
symlinks. The post-bundle step is used because:
* the Mac App Store signing must re-sign every Mach-O after assembly anyway, so assembly and the signing list sit together;
* `tauri.conf.json` and the Developer ID path stay untouched;
* the step refuses an executable that is not the staged onedir one, a name already present in the .app, and a symlink that
  leaves the bundle. The only exception is `Resources/Licenses` when it is identical to the launcher's own copy. The bundler would
  overwrite silently.

Build the launcher for this flavour without `LAUNCHER_ADHOC_SIGN`. The step changes the bundle after the bundler, so any seal the
bundler applied would be invalid.

**Evidence (ad hoc, arm64, macOS 27.2).** The onedir sidecar was put in a minimal bundle and signed inside-out ad hoc with
`app-sandbox`, `network.client` and `network.server`, and no hardened runtime. It was started with
`serve --exit-on-stdin-eof`, `PROJECTS_PORT=0` and `AGENTIC_OS_HANDOFF=stdout`, with no `_PYI_*` variables. Observed:
* the hand-off line after about 1.0 s;
* `GET /` returned 200, and `/api/health`, `/healthz` and `/api/ui-config` returned 401 without a session;
* every write landed in the app's container, and nothing was written outside it;
* every library mapped from `Contents/Frameworks`;
* no `_MEI` directory was created;
* a graceful uvicorn shutdown on stdin EOF.

The same results held with a small sandboxed host executable that spawns the sidecar as a nested child signed with
`app-sandbox` + `inherit`, which is the launcher's shape. The real Tauri launcher with the embedded tree, the Mac App Store
identity and a provisioning profile are milestone M4.

## 11. The `mas` flavour of the launcher (milestones M2 and M3)

Owner decision of 2026-12-16 (scope): the sandboxed Store build runs the control plane (Projects and Sidekick, the sidecar on
127.0.0.1). It connects over HTTP to the business apps and agents wherever they already run: started from the DMG or from
Docker on the same Mac, or in a hosted deployment. It starts and stops no container. This section describes what is built. It
supersedes the "compile out" rows of sections 3 and 6 for the launcher; the sidecar packaging (onedir, B1) and signing (B6, B7) are
separate milestones.

**Build.** `cargo build --features mas` (macOS only; a `compile_error!` stops it elsewhere), or
`cargo tauri build --config tauri.mas.conf.json`. The overlay sets `build.features = ["mas"]` and the dedicated bundle identifier
`io.redevops.agentic-apps.r0prime.mas` (D-MAS-3, as recommended; still an owner decision). It builds only the `.app` bundle target
and gives a Store-specific `longDescription`. Without the feature nothing changes: the Developer ID DMG, Windows and Linux
builds compile the same commands, capability and opener as before. The only addition to them is a `flavour` command that
answers `default`.

**What is compiled out** (`#[cfg(not(feature = "mas"))]` in `deploy/launcher/src-tauri/src/main.rs`): `docker_available`,
`advanced_docker_up`, `advanced_docker_down`, `advanced_docker_purge`, `list_installable_apps`, `apps_status` and
`apply_selected_apps`, together with every helper they use (the compose path, the `.env` generator, the registry hint, the
compose dispatch). With them goes the only code path of the launcher that downloads code (`docker compose up` pulls
images). The sidecar's installers
(`agentic_os/mission/pair_real.py`, `libreoffice_app.py`, B3) are excluded at the sidecar build (`excludes=` in the spec,
milestone M1), not here.

**Environment names.** The launcher compiles in the list of environment variables it passes to the sidecar
(`sidecar_env.rs`, generated by `scripts/generate_sidecar_env_names.py`). The mas flavour compiles in
`runtime_env_names_mas.txt`, the same list without the generator's `NOT_IN_THE_STORE`. The Store bundle check
`launcher.no_docker` refuses the bytes `docker` anywhere in the launcher executable. `DOCKER_HOST` is left out of the Store list:
only the container-engine check (`agentic_os/mission/container_runtime.py`) reads it, and the sandboxed Store sidecar cannot
connect to an engine socket outside its container. Every other build keeps passing it. The generator fails when a name it
would put in the Store list holds those bytes, so each new one is decided by name.

**Command lists and capabilities.** `build.rs` keeps three lists: `APP_COMMANDS` (both flavours), `DEFAULT_ONLY_COMMANDS` and
`MAS_ONLY_COMMANDS`. It reads `CARGO_FEATURE_MAS` and points tauri-build at `capabilities/` (default) or `capabilities-mas/`
(mas), so each build compiles exactly one capability: `default.json` or `mas.json`. The handler list in `main.rs` is one
`generate_handler!` with a `#[cfg]` on each flavour-specific entry. `tests/test_launcher_tauri_config.py` keeps the lists, the
handler and both capability files in sync. It also checks that no mas command or permission names docker, compose, install
or purge, and that every item of the Docker and Apps sections of `main.rs` is gated. The Rust test
`the_flavour_and_its_compiled_capability_agree` reads the capability that tauri-build actually compiled (OUT_DIR), in both
flavours.

**The Apps view** (`src/linked_apps.rs`, `view-apps` in `ui/index.html` and `ui/app.js`), the same in both flavours since B-M4.
It lists the services of the suite the person imported (its connection manifest, `deploy/apps/MANIFEST.md`: the Projects
console, the domain suites and the cores of its profiles, at the ports `./suite.sh` published) and the services linked by
hand. The launcher keeps no list of apps or ports of its own. Each row shows the address, a status and Open; the view also
shows the command that starts the suite in the folder the manifest names (`./suite.sh up`, `./suite.sh status`). The Store
build says that the suite runs outside the app, on this Mac or another computer. Neither build runs the command. The status
comes from each service's own health path as its manifest names it (`/health` for a suite, `/healthz` for the console,
`/health` when none is named). The launcher reads it, the page never does. The launcher sends no credential, follows no
redirect, reads at most 16 KiB and allows 3 s per service, host name resolution included (it runs on a helper thread inside
the budget; an IP literal needs none). The view shows a fixed sentence: running, running but its system not connected
(`connected: false`), asks for a sign-in (401/403), redirects elsewhere (3xx), an error code, or not reachable.
- **Transport.** Plain `http://` is accepted only for this Mac and private network hosts: loopback, RFC 1918, link-local,
  fc00::/7 (and their IPv4-mapped forms) and `.local` names. Any other host must use `https://`, so Open never sends the user,
  or what they type, over cleartext to the internet. Plain http goes over a socket of the launcher. https goes through
  NSURLSession (ephemeral, system trust store, App Transport Security with its defaults) with a delegate: a redirect is not
  followed, every authentication challenge except server trust is cancelled (no Kerberos or enterprise single sign-on
  credential is offered), and the read stops at 16 KiB.
- **Addresses** come from the per-installation configuration (the sidecar's `config` command), which accepts an address only
  when it is http(s) under the rule above, with no user name or password, no query and no fragment. The launcher parses each
  one again before it probes or opens it. The earlier per-row addresses (`linked-apps.json`) are no longer read.
- **Open** hands the address to LaunchServices, parsed again by the launcher.
- **Local Network prompt.** A row that points at a private network address or a `.local` name makes macOS 15 and later ask the
  user for Local Network access on the first status check. The Store Info.plist carries `NSLocalNetworkUsageDescription`
  (section 13). Rows on this Mac (127.0.0.1) do not trigger it.

**Store name and wording.** The mas launcher sets its window title to `rAIls Apps`, the name of the App Store record and of
the bundle (Guideline 2.3.8). The overlay may not touch `app.*`, so `main.rs` sets the title at start (`STORE_WINDOW_TITLE`).
When the launcher answers `flavour` with `mas`, the page also replaces its title, heading and tagline, drops the release line,
and drops the candidate and Docker wording (Guideline 2.2). The default build's window and page are unchanged.

The About record (`Licenses/about.json`) is the same file in both flavours and names the default build's product, version,
release line, build mode and bundle identifier. In the mas flavour the shown facts come from the Store app itself:

* Launcher About / Legal: Product `rAIls Apps`; Version, Build and Bundle identifier from the bundle's Info.plist
  (`CFBundleShortVersionString`, `CFBundleVersion`, `CFBundleIdentifier`, read through `NSBundle` by the mas-only command
  `store_identity`); no release line, build mode or launcher version.
* The sidecar's public `/about/` page: `about_ui.store_script` fills the page script's `STORE` line with the same values
  (`distribution.store_identity`, the Info.plist next to `Contents/MacOS/redevops-sidecar`); no release line, candidate tag or
  launcher binary.
* The sign-in panel and the service-lost notice of the Projects UI (`local_capability_shim.js`) name the `rAIls Apps` window.
* The notices file (`build-licenses.sh` with `SIDECAR_FLAVOUR=mas`): its title line is `rAIls Apps (macos)`, and reference notices
  that have a `title_mas` / `note_mas` in `components.json` use that wording.

The approved legal slot texts are shown as approved, in both flavours.

**Opening the UI (M3).** In the mas flavour `open_ui` hands `http://127.0.0.1:<port>/#lc=<code>` to `NSWorkspace openURL:`
on the main thread. It writes no redirect file and spawns no `open`. This is a revision of SR-01; the analysis is in
`docs/LOCAL_API_SECURITY.md` section 4.3.1. The default flavour's opener is unchanged.

**Left for M4/M5** (M4 is done: section 13; the entitlements became final there, with `files.user-selected.read-only`
and `files.bookmarks.app-scope` from section 12). Wire `packaging/stores/macos-mas/*.DRAFT.plist` into the signing pipeline: the app entitlements
`app-sandbox`, `network.client` (the handshake and the probes) and `network.server` (the sidecar), and the helper `inherit`.
Add the privacy manifest. Answer `ITSAppUsesNonExemptEncryption` (D-MAS-4). Run the ignored LaunchServices test on a desktop
session. Run a sandboxed run of the signed `.app`: Open, the status probes and App Data prompts.

## 12. Folders the user grants (milestone M2B)

**Problem.** In the sandbox `~` is the app's container. A path typed into Projects' Data sources, Add source, Local files (for
example `~/Downloads/contracts`) pointed into the container or at a folder the sandbox does not let the app read, so Connect &
scan found nothing.

**Measured first** (macOS 27.2, arm64, ad hoc signatures, scratch bundle ids). A sandboxed host app with `files.user-selected.read-write`
(later repeated with `read-only`, below) and `files.bookmarks.app-scope` received a folder through LaunchServices (`open -a <app> <folder>`, the same Apple Event as Finder's
Open With). Its nested child was a frozen Python program signed with `app-sandbox` + `inherit` that calls CoreFoundation through `ctypes`.

| Check | Result |
|---|---|
| Child and parent list the folder before any grant | both denied (EPERM / NSCocoaErrorDomain 257) |
| Parent, after the hand-over | reads the folder |
| Child that was already running before the hand-over | reads the folder: the access the parent obtains reaches a running `inherit` child at once |
| Child spawned after the hand-over | reads the folder |
| Parent creates an app-scoped, security-scoped, read-only bookmark | 812 bytes |
| Child resolves the parent's bookmark (`CFURLCreateByResolvingBookmarkData` + security scope) | refused, CFError 259, whether the child started before or after |
| The same, child signed with the app's own signing identifier | resolves and reads |
| Another app (other bundle id) resolves the bookmark | refused, CFError 259 (the bookmark is app-scoped) |
| Fresh launch: parent resolves the stored bookmark and starts accessing | reads; a child started before that reads at once; one started after reads too |
| Parent stops accessing | parent and both children are denied again at once |

So the key question has a mixed answer. An `inherit` child shares the parent's sandbox, including access the parent obtains
or gives back while the child runs. The child cannot resolve the app's app-scoped bookmarks unless its code-signing identifier
is the app's. Giving the sidecar the app's identifier was not adopted: it was shown only with ad hoc signatures, and with a team
identity the bookmark scope may also depend on the application-identifier entitlement, which a nested `inherit` helper must not carry.

**Design** (option b: the launcher holds the access; the sidecar is told the folders).
- **Launcher, mas only** (`deploy/launcher/src-tauri/src/folder_grants.rs`).
  - A Folders view with "Choose folder…" shows `NSOpenPanel`: folders only, several at once, prompt "Allow access".
  - A folder handed over by LaunchServices (`RunEvent::Opened`: Open With, `open -a`) is kept the same way.
  - For each folder the launcher keeps an app-scoped, security-scoped, read-only bookmark in `folder-grants.json` (0600, at most
    32 folders) in the app's config directory, which is in the container.
  - At every start it resolves each bookmark and starts accessing it. A stale bookmark is made again; a bookmark that no longer
    resolves is listed as "Not available".
  - Each time the view lists the folders, the launcher tries to open each held folder for listing, at the place its bookmark
    resolved to. The checks run side by side and the list waits at most 1.5 seconds for them. The states:
    - "Readable." (`ok`): the access is held and the folder could be opened just now.
    - "Not readable" (`unreadable`): the access is held but the system refused to open the folder, for example after its
      permissions were removed with `chmod 000`. Holding a bookmark is not reported as readable (OS-store check 11.1, Store build 6).
    - "Not available" (`unavailable`): the bookmark no longer resolves, the folder is no longer at that place (moved to the
      Trash, deleted, renamed while the app runs), or its disk is not connected or did not answer in time. The page shows any
      state word it does not know the same way.
  - The sidecar's record still lists a held folder that cannot be read now: the record says what was granted. The sidecar checks
    that it can read a folder before it registers it and again at every read, so the record gives no access that the system refuses.
  - Remove stops accessing and deletes the bookmark.
  - Commands `folders_list`, `folders_choose` and `folders_remove`: in `MAS_ONLY_COMMANDS`, in `capabilities-mas/mas.json` and
    `#[cfg(feature = "mas")]` in the handler. The page sends only ids; paths are shown as text in read-only fields.
- **The channel.**
  - The mas launcher starts the sidecar with `serve --exit-on-stdin-eof --folder-grants-on-stdin`.
  - It writes one line on the sidecar's stdin, the tether pipe only it holds: `{"folder_grants": ["/abs/path", ...]}`. It writes
    the line after the handshake and after every change.
  - Nothing goes through a file, the environment or HTTP. The default flavour passes no flag and writes nothing.
- **Sidecar** (`agentic_os/desktop_folder_grants.py`; `agentic_os/desktop_sources.py`).
  - A typed path that resolves to a granted folder, or into one, counts as the user's pick, so Connect & scan needs no Sidekick
    proposal. A typed `~/Downloads/x` works because the container's `Downloads` is a link to the real folder.
  - The folder policy still applies. In the sandbox it runs a second time against the account's real home folder, so `~/.ssh` and
    the home folder itself stay refused.
  - A folder the process cannot list is refused as `not_found` before anything is scanned.
  - Withdrawing a grant ends the registrations it admitted (audit `grant_withdrawn`).
  - A malformed record empties the list (fail closed).
- **Entitlements** (applied in `packaging/stores/macos-mas/app.entitlements.plist`, section 13): main executable `com.apple.security.files.user-selected.read-only` and
  `com.apple.security.files.bookmarks.app-scope`. Read-only is enough. Nothing writes into a picked folder:
  - the scan opens files `O_RDONLY`;
  - the session index lives in a private temporary directory;
  - text extraction runs in a temporary working directory;
  - the grant store and the audit live in the container;
  - the launcher has no export or save panel.

  Whatever the entitlement, the launcher's bookmarks are read-only (`SecurityScopeAllowOnlyReadAccess`). With `read-only` the app
  received the folder, stored and resolved its bookmark after a restart, and the end-to-end Connect & scan indexed it. Write checks
  gave these results: on a file in the picked folder, `file-write-data` and `file-write-unlink` were denied; on a file in the
  container, the same operations were allowed. The helper stays `app-sandbox` + `inherit` only. Optional Info.plist `CFBundleDocumentTypes` for `public.folder` (role Viewer,
  rank None) lets Finder offer the app in Open With and accept a folder dropped on the Dock icon. `open -a` works without it.

**End-to-end evidence** (same Mac, ad hoc signatures).
- A stand-in launcher around the real onedir sidecar resolved a stored bookmark and sent the record. Driving the sidecar's API
  over loopback, Connect & scan of the typed `~/Downloads/<folder>` registered it and indexed 4 of 4 files, the PDF included,
  parsed in the `extract-text` grandchild.
  - A folder inside it was also registered.
  - `~/Downloads` itself was refused (`not_found`: the sandbox does not let the process list it).
  - After the host stopped accessing and sent an empty record, the listing was empty and Connect & scan was refused (`not_found`).
  - Closing the tether stopped the sidecar cleanly.
  - Control: a record naming the folder while the host held no access first registered a source that scanned 0 files. That run is
    why the `not_found` check above was added. With the check, every Connect & scan in the control run is refused (`not_found`).
- The real mas launcher (`cargo tauri build --config tauri.mas.conf.json`), re-signed under a scratch id with the two entitlements,
  was checked with `sandbox_check`.
  - Before any grant it was denied the folder.
  - After `open -a` the folder was allowed, and `folder-grants.json` (0600) held one bookmark. A sibling folder was still denied.
  - After a quit and a fresh launch the folder was allowed again, through the stored bookmark.

**App Review steps** (the reviewer's path to the folder feature; the notes for App Review repeat them).
1. Open the app. In the launcher window, click **Folders**.
2. Click **Choose folder…**, pick a folder that holds a few documents (PDF, Markdown, text), and click **Allow access**. The
   folder is listed as "Readable."
3. Click **Back**, then **Start & open**.
4. In Projects, open a project, then **Data sources → Add source → Local files**.
5. Type or paste the folder path shown in the Folders view (for example `~/Documents/Contracts`), then click **Connect & scan**.
   The files are indexed.
6. To revoke access, open **Folders** and click **Remove** next to the folder. The source is detached at once.

The app reads only folders the user picked (or handed over through Open With or a drop on the Dock icon). It never asks for Full
Disk Access and does not read other locations.

**Not verified.**
- The panel itself was not driven: clicking in it needs a person. The bookmark code after the panel is the same as after a
  LaunchServices hand-over.
- The launcher's own sidecar start, which would open the browser, was not run.
- Nothing was run with an Apple Distribution identity and a provisioning profile.
- Whether App Review accepts a folder grant that a helper process uses is a review question.

## 13. Store build: assembly, signing and Store metadata (milestone M4)

The Store build is made by `packaging/macos/build-mas.sh --build-number <N>` on an Apple-silicon Mac with the pinned toolchain.
It ends with an ad-hoc signed `.app` and an unsigned `.pkg` (local tests), or, with `--assemble-only`, with the unsigned assembled
`.app` that the owner signs for real. No other build changes: the Store metadata, the sidecar's Store flavour and the overlay are
read only by this path.

**Steps.**

| Step | What |
|---|---|
| sidecar | `SIDECAR_LAYOUT=onedir SIDECAR_FLAVOUR=mas`: pass 1, notices, pass 2 with the Licenses folder, staging (section 10) |
| launcher | `build-launcher.sh` with `LAUNCHER_CONFIG=tauri.mas.conf.json` (cargo feature `mas`, product name "rAIls Apps", category Business, minimum macOS 12.0) and `LAUNCHER_BUNDLES=app`, without the bundler's ad-hoc seal |
| assemble | a copy of the bundler's `.app`; `embed-onedir-sidecar.sh`; `mas_bundle.py info` merges `packaging/stores/macos-mas/Info.plist.additions.plist` and sets `CFBundleVersion` to the build number; `PrivacyInfo.xcprivacy` goes to `Contents/Resources`; static checks; the tree digest (`APP-DIGEST.txt`) identifies the unsigned app |
| sign | `sign-mas.sh`: inside-out from `mas_bundle.py sign-plan` (which uses `macho_sign_order.py`), each file with an explicit identifier: libraries `<id>.<path>` with no entitlements, `Contents/MacOS/redevops-sidecar` as `<id>.sidecar` with `app-sandbox` + `inherit`, the bundle as `<id>` with the app entitlements. No `--deep`, no hardened runtime (not required by the Mac App Store; the sandbox is). The real mode embeds the profile as `Contents/embedded.provisionprofile` and adds the application and team identifiers the profile grants |
| package | `productbuild --component <app> /Applications [--sign <installer identity>] <pkg>` (signed in the real mode only) |
| checks | `mas_bundle.py check --signed`: `codesign --verify --strict --deep` (verification only), the identifier and the entitlements of every Mach-O read back per role, every Mach-O signed and only in `MacOS`/`Frameworks`, arm64 with a minimum OS at most `LSMinimumSystemVersion`, the Store keys, no App Transport Security exception, the privacy manifest, a 1024-pixel icon, no `docker` bytes in the launcher, the Store exclusions absent from the sidecar archive; `pkgutil --check-signature` (must be signed in the real mode) |

**Store metadata** (`packaging/stores/macos-mas/`): app entitlements `app-sandbox`, `network.client`, `network.server`,
`files.user-selected.read-only` (section 12: nothing writes into a picked folder), `files.bookmarks.app-scope`; sidecar
entitlements `app-sandbox` + `inherit`; libraries none.
Info.plist: `CFBundleShortVersionString` 1.0 (the App Store Connect record), `LSApplicationCategoryType`
`public.app-category.business`, `LSMinimumSystemVersion` 12.0, `ITSAppUsesNonExemptEncryption` false (standard encryption only;
the app is not offered in France or China mainland), copyright, `NSLocalNetworkUsageDescription` ("rAIls Apps checks whether
the business apps you connect on your local network are running.", for an Apps-view row on a private network address, section
11), and `CFBundleDocumentTypes` with one entry for `public.folder` (role Viewer, rank None: Finder offers the app in Open With
and the Dock icon accepts a dropped folder, which the launcher keeps like a picked one; the app never becomes the default handler
for folders). The privacy manifest declares no tracking and no collected data,
and the required-reason entries of the audit (file timestamps C617.1 and 3B52.1, system boot time 35F9.1, disk space E174.1).

**Minimum macOS 12.0.** The build is arm64 only, like the DMG. App Store Connect accepts an Apple-silicon-only Mac build only
with a minimum of macOS 12.0 (the Tauri App Store guide: "If you prefer to only support Apple Silicon instead, you must change
`minimumSystemVersion` to `12.0`"). The overlay compiles the launcher for 12.0 and the check confirms that no Mach-O needs more.

**App Transport Security.** No `NSAppTransportSecurity` key. ATS governs the URL Loading System (NSURLSession) and web views, not
lower-level networking ("ATS doesn't apply to calls your app makes to lower-level networking interfaces like the Network framework
or CFNetwork", Apple, Preventing Insecure Network Connections). Since macOS 14, ATS no longer allows connections to IP addresses by
default (`NSAllowsLocalNetworking`), so a `http://127.0.0.1` load through NSURLSession would need an exception. The app makes none:
the launcher reaches the sidecar and the linked apps' plain-http addresses over its own sockets, https goes through NSURLSession
with default ATS, the window loads only the app's own pages (`tauri://`, IPC), the UI opens in the user's browser through
LaunchServices, and the sidecar uses Python's sockets and OpenSSL.

**Sidecar Store flavour** (`SIDECAR_FLAVOUR=mas`, onedir only). The spec leaves out of the archive:
`agentic_os.mission.pair_real` (the PAIR/Ollama installers: `installer -pkg`, `curl … | sh`), `agentic_os.integrations.libreoffice_app`
(runs a LibreOffice binary found on the system), and `agentic_os.control_plane` with `agentic_os.views` (pages the desktop entry
does not mount, which load Google Fonts). Nothing in the serve/bootstrap closure imports them. A PyInstaller runtime hook sets
`AGENTIC_OS_DISTRIBUTION=mas` before any application code runs (`agentic_os/distribution.py`); there the VibeXGen generator and
publisher have no built-in endpoint (only `VIBEXGEN_BASE_URL`) and the demo deployment inspection has no default target, so the
app contacts no vendor service on its own initiative ("Data Not Collected"). Every other build keeps its defaults.

**Owner signing and upload.** `packaging/macos/owner-sign-upload-mas.sh` runs on the owner's Mac: it checks a clean checkout, the
unsigned app's tree digest and the provisioning profile (a Mac App Store profile of this bundle id, not expired, no devices); runs
`sign-mas.sh` in the real mode with the Apple Distribution and Mac Installer Distribution identities; then
`xcrun altool --validate-app` and `xcrun altool --upload-package --wait` with an App Store Connect API key (`--api-key`,
`--api-issuer`, `--p8-file-path`). The key file is passed by path and never printed.

**No quarantine attribute (error 91109).** The first upload failed processing because `Contents/embedded.provisionprofile` carried `com.apple.quarantine` (a browser-downloaded profile; macOS `cp` propagates it even with `-X`): App Store Connect refuses a package in which any file has it, so `sign-mas.sh` writes the profile with `cat`, clears the attribute from the whole copy (`xattr -drs`) before signing, and stops before `productbuild` if any file still carries it; `mas_bundle.py check --signed` reports it as `xattr.no_quarantine`.

**Evidence (ad hoc, arm64, macOS 27.2, 2026-12-16).** `build-mas.sh --build-number 1` built the whole chain from the pinned
toolchain in a clean environment: 8 Mach-O files (6 libraries, the sidecar, the launcher), all arm64, minimum OS 11.0 to 12.0 (none
above `LSMinimumSystemVersion` 12.0); the frozen sidecar archive lists `agentic_os.projects_api` and the Store runtime hook and none
of the four excluded modules. Every static and read-back check passed; `codesign --verify --strict --deep`: valid on disk,
satisfies its Designated Requirement; `pkgutil --check-signature`: no signature (ad-hoc mode). Then, from a scratch copy:
* **The launcher** (the real Store `.app`) started sandboxed: its running process carries exactly the five app entitlements, it
  created `~/Library/Containers/io.redevops.agentic-apps.r0prime.mas/` (its working directory; WebKit data inside it), wrote
  nothing outside it, and showed its 560x640 window with the mas main view (Check this device, Start & open, Stop; Apps, AI agents,
  About / Legal; no Docker control). It was stopped by its PID.
* **The sidecar path**: the launcher's Start is a button with no non-GUI trigger, so the same bundle was re-signed by `sign-mas.sh`
  with a small stand-in main executable that spawns `Contents/MacOS/redevops-sidecar` the way the launcher does (the M1 method),
  under the same bundle identifier. The sidecar ran as its sandboxed `inherit` child: hand-off after 1.1 s, listening on
  127.0.0.1 only, `GET /` 200, `/api/health`, `/healthz` and `/api/ui-config` 401; it mapped code only from the bundle, wrote only in
  the container (`Data/Library/Application Support/io.redevops.agentic-apps/authority/…`, `Data/tmp/agentic-os-presence/…`), created
  no `_MEI` directory, and shut down on stdin EOF (uvicorn graceful shutdown, then signal 15 as in M1).
* The unified log showed no sandbox denial for either process (this macOS build may not report them there).

**The full UI under the sandbox (`packaging/macos/sandbox_ui_check.py`).** The run above asked only for `/` and API refusals.
TestFlight build 1.0 (1) then opened a blank page: `/` was 200, but every `/assets/*` script and stylesheet was a 500. Python's
`mimetypes` reads `/etc/apache2/mime.types` on first use; the file exists, the App Sandbox refuses the open (`PermissionError:
[Errno 1] Operation not permitted`), and `mimetypes.init()` keeps no table after the failure, so every static file failed. The
server now sets its content types up at start (`agentic_os/mime_types.py`, from `projects_entry.main` and every `SafeStaticFiles`):
system files when they can be read, Python's built-in table when they cannot, and the UI bundle's own types (`.js`/`.mjs`
`text/javascript`, `.css`, `.svg`, `.woff2`, `.json`, `.png`, `.ico`, `.html`) registered explicitly in every flavour. A 500 from
the static files is logged with its exception class. The check that would have caught it: `sandbox_ui_check.py <unsigned app>
--work <empty dir>` copies the app under a scratch bundle id (`io.redevops.sandboxspike.*` only; the real app's container is never
used), swaps in the stand-in host (`sandbox_check_host.c`), signs the copy with `sign-mas.sh` (ad hoc), confirms that both
processes are sandboxed, exchanges the launch code for a session and requires 200 with the right type for `/`, every script and
stylesheet `index.html` names and every file of the bundled `assets/`. `tests/test_mas_sandbox_full_ui.py` runs it when
`RDO_MAS_SANDBOX_APP` names an assembled Store app (macOS only; skipped otherwise and in CI). A sandboxed survey of the other
system reads Python makes on first use (TLS trust store and OpenSSL config, `/etc/localtime` and zoneinfo, `pwd`/`getpass`,
`platform`, `locale`, `uuid`, DNS and services) found them readable; POSIX semaphores (`multiprocessing.Lock`, `ProcessPoolExecutor`)
are refused, and no first-party sidecar code uses them.

## 14. Credentials a person enters (the credential store and its key)

A Store app started by LaunchServices has no shell environment, and the launcher starts the sidecar from an allowlist
(`sidecar_env.rs`), so a key "named by an environment variable" can never reach it. The Store build keeps each credential a
person enters (a model's API key, an app's token) as an AES-GCM encrypted file in its own container:
`~/Library/Containers/<bundle id>/Data/Library/Application Support/io.redevops.agentic-apps/credentials/app/<name>.enc` (0600,
directory 0700), written by `EncryptedFileSecretStore` behind a `ProductionCredentialBroker` (`agentic_os/secrets/`), opened by
`agentic_os/desktop_credentials.py`.

The store's 32-byte master key is not in the container. It is a generic-password item in the person's Keychain
(service `io.redevops.agentic-apps.credentials`, account `credential-store-master-key-v1`) that the launcher creates with random
bytes on the first start and reads once per run through the Security framework (`SecItemCopyMatching` / `SecItemAdd`,
`deploy/launcher/src-tauri/src/credentials_key.rs`; never the `security` command). The data protection keychain is used
(`kSecUseDataProtectionKeychain`, `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`, not synchronizable): the Store signing's
`com.apple.application-identifier` gives the app its own access group, so no `keychain-access-groups` entitlement is added. An
ad hoc test build has no application identifier; there the data protection keychain answers errSecMissingEntitlement and the
launcher uses the login keychain instead. An item of the wrong size is never overwritten (that would make every saved
credential unreadable for good): the launcher starts the sidecar without a store.

The key reaches the sidecar only on its stdin, the tether pipe that only the launcher holds: `serve ... --credentials-key-on-stdin`
and one line `{"credentials_key": "<base64url>", "credentials_store": "macos-keychain"}` right after the start, before the
folder-grants record. The first key is kept
for the life of the process. The key is never on a command line, in the environment, in a file or in a log, and no page or
route ever receives it or a stored value: routes say only whether a value is kept. If the Keychain item is lost (for example
the Mac was replaced and the container restored) while saved credentials exist, the launcher makes NO new key (it could not open
them) and says so, naming the credentials folder to move away for a fresh start. A sidecar handed a key that opens none of the
saved credentials does not open the store either (`desktop_credentials.KEY_MISMATCH`): it never starts as if it were empty.

Every build keeps a non-secret note of which store holds the key, `<app data dir>/credentials-key.where`, written once a key is
established. A later start uses that store or stops with words: a desktop keyring that does not answer today (KeePassXC not
started yet, a start over SSH without a session bus) never leads to a new key file. Two starts of the app obtain the key one
after the other (`credentials-key.lock` beside the note), the stored item is read back after a create, a keyring with more
than one matching item is refused, and a second copy of the launcher exits at once (`launcher.lock`). The key is read on a
thread of its own, outside the launcher's locks, and waited for at most 150 s (a keyring's unlock prompt waits for the person).
A control plane started while the key could not be read runs without the store; once the key can be read, the Model and
connection actions other than status and detection ask the person to Stop and Start it first.

The default flavour (Developer ID DMG, Windows, Linux) has the same store and sends the same record. Only where the master key
lives differs: on macOS a Keychain item of its own (service `io.redevops.agentic-apps.r0prime.credentials`, so the Store item
above is never shared or replaced); on Windows a generic Credential Manager credential (target
`io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1`, `CredReadW` / `CredWriteW`, protected by DPAPI
for the user); on Linux a Secret Service item (attributes `application=io.redevops.agentic-apps.r0prime`,
`purpose=credential-store-master-key-v1`, in the `default` collection, over the session bus). Only when no Secret Service answers
(for example a strict snap without the `password-manager-service` interface) does the launcher keep the key in a file,
`<app data dir>/credentials-key` (0600 in a 0700 directory, made complete under a temporary name and linked into place, read
with `O_NOFOLLOW` and checked on the opened file), and the record says `"credentials_store": "key-file"` so the app can
say that anyone who can read the user's files can read the keys. Debug builds only: `RDO_CREDENTIALS_ITEM_SERVICE` names a
scratch item instead (never a name starting `io.redevops.agentic-apps`). Verification: each store path is unit-tested against a
fake item (`credentials_key.rs` tests), the Windows and Linux code is compiled for those targets, and the Store Keychain path is
checked by the owner on a TestFlight build; the record, the store and the internal API by `tests/test_desktop_credentials.py`.

**The model that answers Sidekick (UIA-05).** The launcher's Model view (every build since the store above is in every build) offers
two ways, both going through the
same per-category authorization as the browser's "Where your words may go" screen (`agentic_os/model_egress.py`):

- *On this Mac*: "Look for a model server on this Mac" asks Ollama (`127.0.0.1:11434`) and LM Studio (`127.0.0.1:1234`) for
  `GET /v1/models` (loopback only, no key, no proxy, no redirect, 1.5 s each) and lists their models; "Use this model" allows it.
  `AGENTIC_OS_LOCAL_MODEL_SERVERS=Name=http://127.0.0.1:8080;...` replaces where it looks (non-loopback entries are ignored).
- *At an address*: address, model name and API key of an OpenAI-compatible server. The address follows the launcher's rules
  (`linked_apps::parse`: plain http only to this Mac and private networks); the sidecar applies the same rule again before a
  key is kept. The key goes to the credential store under `model/<endpoint id>`; the view shows only "Key: saved". "Test"
  makes one real minimal chat request and reports the outcome in plain words (answered, refused the key, no such model, nothing
  answered, not an OpenAI-compatible server, a redirect that was not followed).

Each action runs `redevops-sidecar model` as a managed process tree with ONE JSON request line on its stdin (the input and the
credential store's key); nothing but the word `model` is on its command line. The browser's model screens use the same data:
`GET /api/model-egress` reports `credentials.available` and `key_stored`, `POST /api/model-egress` accepts `key`, and
`POST /api/model-egress/{id}/test` and `GET /api/model-egress/local` serve the same Test and detection
(`docs/USER_CONTEXT_API.md`).
