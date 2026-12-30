# Real-build UI audit: Agentic Apps R0-prime_0.1.12_amd64.deb (Linux deb, x86_64)

| | |
|---|---|
| Installer | `Agentic Apps R0-prime_0.1.12_amd64.deb` |
| sha256 | `413cb4fec42da554fe44d9433222359072455fbfc71dd076e0ed3c93d9306a8e` |
| Origin | native-packaging run 52722704694 on release/0.6.0 at the freeze commit, `release_state=release`; artifact `redevops-ubuntu-24.04`. These unsigned Linux packages are the final release bytes. |
| Release | r0prime-v0.1.13, desktop 0.1.12 (the rebuild: main plus fixes, frozen in PR #1328) |
| Source commit | `20c9a0cf75ac8667a512cab0c01037344139a4ad` (tree `0e6d98f2cdc4514739303afc8d960c4f5126c9f2`, 0 dirty files) |
| Auditor | independent agent (Claude). Independent human review was not available this cycle. |
| Harness | `packaging/acceptance/ui_audit` at main `a50635ed`, run from a clean checkout mounted read-only in the VM (its Linux drivers equal main at the time of writing) |
| Result | WX-1 and WX-2 pass. No Blocker and no Major. 8 open findings (Minor and Cosmetic). |

## 1. Build identity (from the installed bytes)

The About record shipped in the package (`Licenses/about.json`, schema `redevops.about/1`) reads, before any audit step:
`release_state` release, platform `linux-x86-64`, source commit `20c9a0cf…`, tree `0e6d98f2…`, dirty files 0, version 0.1.12, UI bundle pin `v0.5.21+136ca358` (artifact sha256 `ede07fe7612927f6aeeadb5f83560ca6d49940c70e7de34606952f6e31e3a0c6`), notices 451 components. The launcher's About / Legal shows build Release and commit `20c9a0cf`.

Binaries: installed `/usr/bin` binaries equal the package's own bytes: redevops-sidecar `d8c04fd2fa11153f000eb028de7633e2bc018ad6407f7ee02900d86aabce776f`, agentic-r0prime `3982c57a2af8553295c1c4d17c11f69a6ec769cd5453cf2573376882ef767db5`, rails-mcp `06f3c797fcc9f63e3555c5be0d0527c3450b5559a949452f71fe850c522d00c6`.

Install evidence: `x-deb-up/up-install/install.txt` sha256 `5e52f08018a8b64e7f34da08e1f49db0587517a8a969324340c9cf0c23486734`; `x-deb-up/installed-bin-sha.txt` sha256 `7513c6eaeba101a1e35233b2630d1b73421c46754c85643ed0562697c189ef9c`.

## 2. Environment

- A clean Lima VM cloned from a fresh base for this audit: Ubuntu 24.04.5 LTS, kernel 6.8, QEMU full-system x86_64 emulation (TCG) on an arm64 host.
- Session from `linux/session.sh`: XFCE 4.18 on Xvfb, a systemd user bus, the real gnome-keyring 46.1 Secret Service with a login collection and the gcr prompter, snap Firefox 162.0.2 as the default browser, xdg-utils.
- Installed with apt from the local file through `linux/install.sh` (sha256 checked first); its Depends (xdg-utils, libwebkit2gtk-4.1-0, libgtk-3-0) were resolved by apt; started from the XFCE menu entry (gtk-launch); `desktop-file-validate` passes.
- Emulation makes every step slower (a cold start of the webview about 25 s); no timing finding is drawn from it.
- Model servers are local stand-ins (`common/standin_model.py`): a keyed one on 127.0.0.1:18443 whose dummy key lives in a file outside the evidence folder (logged only by fingerprint) and, on the upgrade VM of the arm64 deb, a keyless one answering as Ollama on 127.0.0.1:11434. No hosted model, account or real credential was used.
- `scratch_instance` is false: the app instance is the normal per-user one on a clean machine, with the real Secret Service.

Evidence passes: `x-deb-up` (0.1.11 GA deb, apt upgrade to 0.1.12; journeys, authority, packaging, sweep, restart, purge) and `x-deb` (same VM after purge and wipe: clean install, first start, single instance, locked keyring). Each pass folder has a `SHA256SUMS` from `common/evidence_index.py`, run inside the VM with the dummy key and the agent token files still present as `--secret-file`; it found no secret and no unredacted launch code. Screenshots and raw evidence are not committed; paths below are relative to the evidence root.

## 3. Retests

### WX-1 (launcher › Check this device, the llm row)

- Nothing configured: "No LLM configured. Recommended free option: Groq …" appears only in this state. PASS. `x-deb/shots/c01-check-device.png` sha256 `0912e7ec0d0f2e4bb05512080aa74b7d8d1d7ffe33361ab3c7a7da3825457215`
- Keyed model authorized and in use: "llm : qa-keyed-1 at http://127.0.0.1:18443, chosen in Settings › Models; it answers your questions. key: saved, encrypted, with this app's other keys; it can be read now. The key that unlocks them is in your desktop's keyring (Secret Service), in an item that belongs to this app." PASS. `x-deb-up/shots/x20-wx1-keyed.png` sha256 `4e0d9f2302fbcac26e5767a89de48498eba5303ef86d0e2f937d89df02e29661`
- Keyring locked: while the app runs it still holds the key, and the row truthfully says it can be read now. After a full quit and relaunch with the login keyring locked, Start & open raises the real gcr "Unlock Login Keyring" prompt; with the prompt cancelled the row says "key: saved, encrypted, with this app's other keys, but it cannot be read now: Your keyring stayed locked (the prompt was dismissed), so saved keys cannot be opened … unlock it, then press Start & open in the app's window again". PASS. `x-deb/shots/c12-check-locked-same-process.png` sha256 `1c2d714a09210cc642d01cb7197cc35e53f33dd710cdde496ff7d09f0923caaa` (same process); `x-deb/shots/c13-start-locked-restart.png` sha256 `dc73e660597cb42ce3104d2ccfd55386bdf2008cb8d8788d6632b55563419b52` (real unlock prompt after restart); `x-deb/shots/c16-check-after-cancel.png` sha256 `ae7269acbd30ee81c7f0e963fbdc46ad7302170920be6fd0fc8ef684bcedd3a3` (prompt cancelled)
- No key material appears in the launcher, the pages, the page texts or the logs (the evidence index scan with the dummy key found none).

### WX-2 (launcher › AI agents › Connect)

"Connected: qa-launcher-agent. It may read: projects.read, missions.read, sources.read. It stops working in 30 days. Copy the settings for your client: they hold no credential, only where the agent's private token file is on this device and the helper that reads it." The settings show only `command` (the app's rails-mcp helper) and `RAILS_TOKEN_FILE`; the token file is never shown (mode 600 where listed). PASS. `x-deb-up/shots/x23c-connect.png` sha256 `b84823cc657eddc74d2d426f9d2ccdf23366fc833604a48b214e70c309a96b02`; `x-deb-up/shots/x23d-connect.png` sha256 `676a1c7d4b93143160a6997a2c881cc04d350682e780bab73e4184ec7705a172`

### Earlier Linux findings (d4588f2f audit)

| ID | Item | On this installer |
|---|---|---|
| L-1 | launcher silent after a cancelled keyring prompt | still present (open below) |
| L-2 | 'opened in your browser' when the opener failed | not re-run here (seen on the arm64 deb) |
| L-3 | raw UTC ISO times in Source health | not re-run here (seen on the arm64 deb) |
| L-4 | removal leaves data and keyring item, unannounced | still present (open below) |
| L-5 | hosted key advice while a local server answers | not re-run here (seen on the arm64 deb) |
| L-6 | 'keychain' on Linux | not re-run here (seen on the arm64 deb) |
| L-7 | refused key framed as not a model server | not re-run here (seen on the arm64 deb) |
| L-8 | ⌘K hint on Linux | still present (open below) |
| L-9 | 'N of 4 left' above five steps | still present (open below) |
| L-10 | 'Release, release line r0-prime.' | still present (open below) |
| L-11 | About / Legal counts and internal path | not re-run here (seen on the arm64 deb) |
| L-12 | other product names | still present (open below) |

## 4. Journeys

- First start and sign-in: Start & open opens the default browser (snap Firefox) at Today and signs in once. A second launch from the menu raises the one window (1 window, 1 process): `x-deb/second-launch.txt` sha256 `8083afcf6f45e0c8735ac36805a07315836c91bf5e86d44cdf8f8f368c736a7c`.
- Keyring: the app's item (application `io.redevops.agentic-apps.r0prime`, purpose `credential-store-master-key-v1`) is created in the login collection when the app first starts its service; no secret value was read by the audit.
- Model: Settings › Models › Look for a model server, then a keyed address with 'the words you type to Sidekick' and 'passages from documents you registered' ticked; Authorize tests it ("Test: The model answered.") and saves the key encrypted.
- Documents and Sidekick: a folder was registered and indexed; Sidekick answered with the citation "[1] plan.txt:1-3" quoting "The Lisbon office opens on 3 March 2027." `x-deb-up/shots/x14-sidekick.txt` sha256 `fb657018facee8fbd98a2432c3a9d7a430ac56430332791c7cd006a139727325` (The one-click "Show the passage" check was run on the arm64 deb.)
- Reminder: only the one carried over from 0.1.11 (see Upgrade); no new reminder was created on this installer. Quiet hours 22:00–07:00 were set in 0.1.12.
- Restart: quit by closing the launcher window (no process or listener remains), relaunch, Start & open: reminder, quiet hours, agents, folder place, approvals, installed app and model are all kept; folder access is confirmed again by design ("You confirm each time you start the app"). `x-deb-up/shots/x-r-today.txt` sha256 `e6a51cf5763ae70f77ddbc9f9eddbd0c00b08d6bec69c373942f82e00b2054e5`; `x-deb-up/shots/x-r-notif.txt` sha256 `5feec1ffa6958b5356a8b7bacdf371fec2747cdccddecc68d893297794b04b1c`
- Sweep of every sidebar section and tab: no error, alert or stuck loading. `x-deb-up/shots/xS1-sweep.json` sha256 `98882d4e3271feead1898ac7916fbddf365e0b5d45168af24fa640b7c861b73d`
- Upgrade (apt upgrade over the 0.1.11 GA deb; the 0.1.11 file's sha256 equals the GA release's published digest): the reminder, the agent created in 0.1.11 and the folder place are kept, and that agent keeps exactly its granted tools (section 5). The reminder that 0.1.11 misparsed as 09:00 UTC is kept with an honest note: "An earlier version of the app set this as 09:00 UTC. If you meant that hour on your own clock, mark it done and set it again." Quiet hours show '—' after the upgrade. `x-deb-up/shots/u12-today.txt` sha256 `9937a23ab9c5e9be1ceb45143eb44a1acfdd1e487f9848d5d877289bd8fb17f9`; `x-deb-up/shots/u13-notif.txt` sha256 `e87c07390bebf8a20bc1071bcfc0d8b9e9896835b1224b88b54a8bac96f5cf2e`; `x-deb-up/shots/u14-agents.txt` sha256 `d5f337d57270790f7359a994413f7de7ba663d3113ace4f121d3c7d4f5f9dc93`
  - This is not a loss caused by 0.1.12: 0.1.11 keeps quiet hours only in the browser page's storage, so they survive a page reload but are already lost on 0.1.11's own restart (new port, new origin). 0.1.12 keeps them across restarts. Not logged as a finding. (Shown on the aarch64 AppImage audit's 0.1.11 run.)
- Removal (apt purge): the program files are gone; `~/.local/share/io.redevops.agentic-apps`, `~/.local/share/io.redevops.agentic-apps.r0prime`, `~/.local/state/io.redevops.agentic-apps` (with the agent token files), `~/.cache/io.redevops.agentic-apps.r0prime` and the keyring item remain, and nothing in the app says so (L-4). `x-deb-up/purge-leftovers.txt` sha256 `1eb1d22ee6c288ff5e347311e5cf2cf6e23a84adea4c6721c4152894b2c940f0`

## 5. Authority (both directions)

Agents: `qa-agent`, connected on the browser Agents page with apps.use, apps.install and apps.records.write; `qa-launcher-agent`, connected in the launcher (read-only by design). Calls go through the app's own rails-mcp helper with `common/mcp_call.py`; the helper reads the token file itself.

- Tool lists match the grants exactly: qa-agent is offered apps_list, apps_get, apps_state_add, apps_state_update, apps_request_install, apps_request_status (no apps_state_list, which needs apps.records.read); the launcher agent is offered only projects, missions and sources reads. `x-deb-up/m-list-725d9b1e579b.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`; `x-deb-up/m-list-6dfa0fe2e369.txt` sha256 `bae9278afe43892da72d17723822add230ed01b1fb23bbb951c1fd65f5921a26`; `x-deb-up/m-list-722a2b45b6d6.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd` (agent created in 0.1.11, after the upgrade)
- Inside a grant, no new prompt: apps_state_add on an installed app (grant **apps.records.write**) saved the record at once; Approvals shows "Nothing is waiting" and the app page shows "Visit on Monday at 10:00 — qa-agent". `x-deb-up/m-state-add.json` sha256 `df845efc145a286ce6594cf0a629aec79522d5524a2b39e51cdd38e69b205118`; `x-deb-up/shots/au4-approvals-after-write.txt` sha256 `ba31a5827975307a4f17b6e68cb2f81c7ad896234e276ab277e9f6aa42bc574f`; `x-deb-up/shots/au6-visit-notes.txt` sha256 `9eba5c174dcb8a25f7eff2f18fd9b673a26336ff1ded6939b420f4768b433c8b`
- Proposal, by design held for a person (owner rule: apps.install authorizes only a proposal): apps_request_install returned state pending with an approval link. The review says "requested as (the agent's own words)", "What approving does: Installs this definition for the tenant local. It gives no agent any permission and changes nothing in any other application." and "An agent needs these permissions to use it (installing grants none)". Approve gave "Done and verified — Verified by reading it back yes — Record qa-visit-notes@1". `x-deb-up/m-propose.json` sha256 `83af4f95400bab359a1abd6ab353691abf65e9ca9eae4fa3d77dae8008c95a70`; `x-deb-up/shots/au3-approved.txt` sha256 `8cd41cbf18a6c74dda834eb3012a88d3391707cb6db9abf3f7d7fb06be3a756f`
- Outside a grant, refused: qa-agent's apps_state_list and the launcher agent's apps_request_install both return "unknown tool …: this agent is not offered that capability"; nothing reached Approvals. `x-deb-up/m-state-list-denied.json` sha256 `4d1c56ba2c61d14c44ff4cf11c147056fac15a5e65c37cb7b46cf64716951a61`; `x-deb-up/m-launcher-propose-denied.json` sha256 `cb2e7f1012c17ef0b45fc6b3a21fe3f8f247f513c138ae7f8d25f8288203e26e`
- Earlier grants survive the upgrade: the agent created in 0.1.11 is offered exactly its granted tools after the upgrade.
- No redundant approval was seen; nothing acted beyond a grant. Reported and verified outcomes are kept apart ("Done and verified", "Verified by reading it back").

## 6. Interactive UI (v0.5.21) on the desktop edition

The interactive-view renderer ships in the served bundle (section 7), but on the desktop edition there is no path that opens an interactive view: the views come from a products registry (`AGENTIC_OS_PRODUCTS`, external product servers), the desktop sidecar does not configure one, and with a valid session `/api/products` and `/api/products/interactive/…` answer 404. So these checks were not exercisable on these bytes, and the reason is the edition, not the harness:

| Check | Result |
|---|---|
| Open an interactive view from Sidekick; scoped questions about a step, an assertion or selected evidence; continue without closing | not exercisable: no view source on the desktop edition |
| Persistence of step, evidence and conversation across app and browser restarts | not exercisable for views; native state persistence passes (section 4) |
| Navigation clicks to evidence | native route: 1 click ("Show the passage" under the citation); interactive route: not available |
| Layouts | launcher window, narrow launcher and browser widths: see section 4 (run on the arm64 deb) |
| Accessibility | keyboard pass on the launcher (arm64 deb); the Linux harness runs no automated accessibility checker (Not covered) |
| Regression of native routes alongside the views | native routes and functions work (sections 4 and 5) |
| Authority inside views | not exercisable; the app's authority paths behave correctly in both directions (section 5) |

Per the scope, what is not reachable on this edition is not audited as a feature and must not be described as a desktop feature in the release notes.

## 7. Packaging matrix (from the installed bytes)

Frozen sidecar archive read with PyInstaller's own reader on the controlling machine; served files fetched from the running app; routes fetched in the signed-in page (the page's fetch wrapper adds the session only to `/api` paths).

| Component or capability | Status | Evidence |
|---|---|---|
| Projects UI bundle v0.5.21+136ca358 | shipped | frozen `agentic_os/projects_ui/`: `.pinned-sha256` `5ffb037c…`, `index.html` `f37f69bf…` (equals the lock), `assets/index-CIc4SrCP.js` `ce22da18d845ac65bf6b7833fd8e0f5d79f8c28413cad9db12c64e0288a7d63a`, `assets/index-COFW0FN6.css` `4d682649523c69cb7b806622f3c00be0cc9f3dd69ff39a8cea2ad0c14f78bb72`, `assets/mockDashboards-Lw4QGbeP.js` `6959df5eb1bdc38bbd3eb77e354093ab5c9e11ae514ad1298d96f21215245e08`; served assets have the same hashes (`x-deb-up/pm-served-assets.txt` sha256 `31895a09508bb5d1caa1434d7da6b4ed6e5eac6a988fb961b06bd4f6fb30d034`); the served `index.html` differs only by the injected local-capability shim; About pin `v0.5.21+136ca358` |
| Interactive components in the served bundle | shipped (inert) | `assets/index-CIc4SrCP.js` (the single app chunk; the interactive components are bundled into it) contains `aos.interactive-view/v1` (2), `/api/products/interactive/` (1), `interactive_view` (10) (`x-deb-up/pm-served-markers.txt` sha256 `786744814da32301264d521034d7ee8d8529f478c196eaa09f562846ad54d068`) |
| Interactive-view endpoints | present, disabled | module `agentic_os.products.routes` (routes `/api/products`, `/api/products/interactive/{view_id}`, product action decisions) and `agentic_os.products.interactive` (`aos.interactive-view/v1`, 'View unavailable or revised') are in the frozen archive; `agentic_os.projects_api` mounts them only with a products registry, which the desktop sidecar does not set; on the running app `/api/products` and `/api/products/interactive/…` answer 404 with a session (`x-deb-up/pm-routes-session.txt` sha256 `c45a74488829371fb25b3a7356b9a1cdba42a739aad4178cc781a3fa13d623f2`) |
| Scoped Sidekick review turns | present, disabled | the review-turn store (`review_turns` table) lives in `agentic_os.products.interactive` and is served only under the disabled products routes |
| Durable investigations and live Mission discovery (#1309) | present in the archive, not served on the desktop | `agentic_os.mission.api` (with `sentinel_ids`) is in the archive, but no desktop module imports or mounts it; the desktop's `/missions*` paths are not app routes (401 at the session gate). Server-side capability |
| Investigation views (#1304) | present in the archive, not served on the desktop | `agentic_os.mission.api` 'scoped mission credential required' and `agentic_os.mission.security_timeline` are in the archive; not mounted by the desktop sidecar |
| Shared UI packaging integration (#1310) | shipped | the sidecar serves the pinned v0.5.21 bundle from its frozen archive (row 1) |
| Autonomous-remediation receipts (#1312) | not applicable to the desktop | the change is confined to the Edge Sentinel app and the sentinel deployment mode; neither is part of the desktop edition |
| Edition boundaries | kept | no server-only route is served on the desktop; the products and mission HTTP surfaces stay unmounted |

Equal on all four Linux installers: the same UI file hashes and module markers were read from each installer's own sidecar (both debs and both AppImages), and the served asset hashes and route answers were taken on each running app.

## 8. Findings

| ID | Severity | Status | Finding | Evidence |
|---|---|---|---|---|
| L-1 | minor | open | Launcher gives no sign that the key store did not open (keyring locked, unlock prompt cancelled): it says 'Running ... opened in your browser'; Check this device and the Models page say the key cannot be read, and unlocking then Start & open recovers without a restart | x-deb/shots/c14-after-cancel.png sha256 f59d82d09f901f2261812e594159640e1c36aa0dcc48d5c9669f2f4bc5b57d3c<br>x-deb/shots/c16-check-after-cancel.png sha256 ae7269acbd30ee81c7f0e963fbdc46ad7302170920be6fd0fc8ef684bcedd3a3 |
| L-4 | minor | open | Removing the app leaves all user data, agent token files and the keyring item, and nothing in the app says so (the Retention text says everything is deleted with the app's data) | x-deb-up/purge-leftovers.txt sha256 1eb1d22ee6c288ff5e347311e5cf2cf6e23a84adea4c6721c4152894b2c940f0 |
| L-8 | cosmetic | open | Search box shows the macOS shortcut hint (⌘K) on Linux | x-deb/shots/c10-local-detect.txt sha256 b0dadd1701cde35f3e329f97b93a0eb06386c4957306cc22cfc67addc7a83602 |
| L-9 | cosmetic | open | 'N of 4 left' above five numbered setup steps | x-deb-up/shots/u12-today.txt sha256 9937a23ab9c5e9be1ceb45143eb44a1acfdd1e487f9848d5d877289bd8fb17f9 |
| L-10 | cosmetic | open | Launcher line 'Release, release line r0-prime.' | x-deb/shots/c01-check-device.png sha256 0912e7ec0d0f2e4bb05512080aa74b7d8d1d7ffe33361ab3c7a7da3825457215 |
| L-12 | cosmetic | open | Other product names: keyring item 'rAIls Apps credential store key', launcher check header 'ReDevOps — device readiness', sign-in tab title | x-deb/shots/c01-check-device.png sha256 0912e7ec0d0f2e4bb05512080aa74b7d8d1d7ffe33361ab3c7a7da3825457215 |
| L-13 | minor | open | After the app quits, its open page shows contradictory banners: 'This page keeps trying and refreshes by itself when the app answers again' and 'this page cannot reconnect on its own' (as DMG MI-2) | x-deb/shots/c13-start-locked-restart.png sha256 dc73e660597cb42ce3104d2ccfd55386bdf2008cb8d8788d6632b55563419b52 |
| L-14 | minor | open | Launcher AI agents list prefixes every agent's grants with 'May read:', also for write and install grants ('May read: apps.use, apps.install, apps.records.write'); the grant names are exact and the browser Agents page describes each truthfully | x-deb-up/shots/x22b-agents.png sha256 2b0a3bb65459b2e7233b569905bc8133c33cd63cb14863d72a78d6acea81a2f4 |

New in this audit: L-13, L-14. L-14 is classed Minor rather than Major because the grant names shown are exact (`apps.records.write`, `apps.install`) and the browser Agents page, where such grants are given, describes each truthfully; only the launcher's verb understates them.

## 9. Harness defects

Not counted as findings.

| ID | What | Handling |
|---|---|---|
| H-1 | the amd64 VM base lacked xdg-utils, so session.sh could not set the default browser | installed xdg-utils (on every Ubuntu desktop) before installing the app; session rerun |
| H-2 | browser.py sweep counted two Sidekick panel buttons ('Where this came from', 'Send') as sidebar sections and reported them 'gone from the sidebar' | excluded; the 47 real views and tabs showed no alert and no stuck loading |
| H-3 | auditor built the gtk-launch id from a desktop file name with spaces without quoting | quoted; second launch redone |
| H-4 | the 0.1.11 GA launcher could not open its file:// launch page in snap Firefox (a property of the old version) | opened a copy of the launch page to sign in to 0.1.11 |

## 10. Not covered

- Interactive views: not exercisable on the desktop edition (section 6).
- Automated accessibility checking: the Linux harness has none; only a keyboard pass was done.
- Real hosted model providers and real accounts: stand-ins only, by the harness rules.
- Wayland and GNOME Shell sessions: the session is XFCE on Xvfb (X11).
- Model error paths, the no-session-bus case, Source health and About / Legal pages were run on the arm64 deb only (same launcher and UI bytes).
- Native x86_64 hardware and GPU: the VM is emulated, with software rendering.
