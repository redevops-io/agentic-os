# Real-build UI audit: Agentic Apps R0-prime_0.1.12_amd64.AppImage (Linux AppImage, x86_64)

| | |
|---|---|
| Installer | `Agentic Apps R0-prime_0.1.12_amd64.AppImage` |
| sha256 | `0a3c4217d3385c2ef27a6cc1405b4cff7b377a39d3d74305f2c754f3be0ffae1` |
| Origin | native-packaging run 52722704694 on release/0.6.0 at the freeze commit, `release_state=release`; artifact `redevops-ubuntu-24.04`. These unsigned Linux packages are the final release bytes. |
| Release | r0prime-v0.1.13, desktop 0.1.12 (the rebuild: main plus fixes, frozen in PR #1328) |
| Source commit | `20c9a0cf75ac8667a512cab0c01037344139a4ad` (tree `0e6d98f2cdc4514739303afc8d960c4f5126c9f2`, 0 dirty files) |
| Auditor | independent agent (Claude). Independent human review was not available this cycle. |
| Harness | `packaging/acceptance/ui_audit` at main `a50635ed`, run from a clean checkout mounted read-only in the VM (its Linux drivers equal main at the time of writing) |
| Result | WX-1 and WX-2 pass. No Blocker and no Major. 8 open findings (Minor and Cosmetic). |

## 1. Build identity (from the installed bytes)

The About record shipped in the package (`Licenses/about.json`, schema `redevops.about/1`) reads, before any audit step:
`release_state` release, platform `linux-x86-64`, source commit `20c9a0cf…`, tree `0e6d98f2…`, dirty files 0, version 0.1.12, UI bundle pin `v0.5.21+136ca358` (artifact sha256 `ede07fe7612927f6aeeadb5f83560ca6d49940c70e7de34606952f6e31e3a0c6`), notices 451 components. The launcher's About / Legal shows build Release and commit `20c9a0cf`.

Binaries: binaries read from the AppImage's own FUSE mount while it ran: redevops-sidecar `d69b8e8dd432585659bf3a9bd353c229890cc4a773a4831f5ac4e0019213c66d`, agentic-r0prime `b619c918e385d465c32f39b2d173a2ec1f8f34eef079c0e1398927b5b474f495`, rails-mcp `bb734f379b4c4a127ecac7d6fab9b91ecae8b2b01a90c1edfe040c5d5e4e41d1`; the running processes executed from that mount.

Install evidence: `x-ai/install.txt` sha256 `1f3197a10c29ea2e7f270aee7a552daaf8d4d601a01b17e8af59181949251aef`; `x-ai/ai-mount-bin-sha.txt` sha256 `15445b9a753546bd0cffdb7938bacb023a42e83195db445a8652cf732c7d746a`; `x-ai/egl-missing.txt` sha256 `8ae84d6ae6c662eba9aa9a010872ef155312a39890af68921ec1e851201102b8`.

## 2. Environment

- A clean Lima VM cloned from a fresh base for this audit: Ubuntu 24.04.5 LTS, kernel 6.8, QEMU full-system x86_64 emulation (TCG) on an arm64 host.
- Session from `linux/session.sh`: XFCE 4.18 on Xvfb, a systemd user bus, the real gnome-keyring 46.1 Secret Service with a login collection and the gcr prompter, snap Firefox 162.0.2 as the default browser, xdg-utils.
- Placed in `~/Applications`, made executable and started directly, as a user does from the file manager. It ran with its own static-pie runtime on fuse3; libfuse2 is not installed and was not needed.
- The amd64 base lacked libegl1, which every Ubuntu desktop has. The first start failed silently because of it (finding L-15); libegl1 was then installed and the audit continued on the same bytes.
- Emulation makes every step slower (a cold start of the webview about 25 s); no timing finding is drawn from it.
- Model servers are local stand-ins (`common/standin_model.py`): a keyed one on 127.0.0.1:18443 whose dummy key lives in a file outside the evidence folder (logged only by fingerprint) and, on the upgrade VM of the arm64 deb, a keyless one answering as Ollama on 127.0.0.1:11434. No hosted model, account or real credential was used.
- `scratch_instance` is false: the app instance is the normal per-user one on a clean machine, with the real Secret Service.

Evidence passes: `x-ai` (clean VM: first start with its own runtime, journeys, authority, packaging, restart, removal) and `x-ai-up` (same VM wiped: 0.1.11 GA AppImage, then 0.1.12). Each pass folder has a `SHA256SUMS` from `common/evidence_index.py`, run inside the VM with the dummy key and the agent token files still present as `--secret-file`; it found no secret and no unredacted launch code. Screenshots and raw evidence are not committed; paths below are relative to the evidence root.

## 3. Retests

### WX-1 (launcher › Check this device, the llm row)

- Nothing configured: "No LLM configured. Recommended free option: Groq …" appears only in this state. PASS. `x-ai/shots/ai01-wx1-nothing.png` sha256 `f7c41fe08b5da7ade9a59ebd84e047075f9d4ebb4f5067a5c59b258beb8478f2`
- Keyed model authorized and in use: "llm : qa-keyed-1 at http://127.0.0.1:18443, chosen in Settings › Models; it answers your questions. key: saved, encrypted, with this app's other keys; it can be read now. The key that unlocks them is in your desktop's keyring (Secret Service), in an item that belongs to this app." PASS. `x-ai/shots/ai20-wx1-keyed.png` sha256 `cc0b7173388d7fd7972d96edd9c7d21723eb9440e2ba8bb6a89e120537c796c6`
- Keyring locked: not re-run on this installer (same launcher code; run on both debs, where it passes).
- No key material appears in the launcher, the pages, the page texts or the logs (the evidence index scan with the dummy key found none).

### WX-2 (launcher › AI agents › Connect)

"Connected: qa-launcher-agent. It may read: projects.read, missions.read, sources.read. It stops working in 30 days. Copy the settings for your client: they hold no credential, only where the agent's private token file is on this device and the helper that reads it." The settings show only `command` (the app's rails-mcp helper) and `RAILS_TOKEN_FILE`; the token file is never shown (mode 600 where listed). PASS. `x-ai/shots/ai23b-connect.png` sha256 `65aa8c481b2845a31479185dcd0abff74017250acfa9a380aeb7b01844e0640c`

### Earlier Linux findings (d4588f2f audit)

| ID | Item | On this installer |
|---|---|---|
| L-1 | launcher silent after a cancelled keyring prompt | not re-run here (seen on the arm64 deb) |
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

- First start and sign-in: Start & open opens the default browser (snap Firefox) at Today and signs in once.
- Keyring: the app's item (application `io.redevops.agentic-apps.r0prime`, purpose `credential-store-master-key-v1`) is created in the login collection when the app first starts its service; no secret value was read by the audit.
- Model: Settings › Models › Look for a model server, then a keyed address with 'the words you type to Sidekick' and 'passages from documents you registered' ticked; Authorize tests it ("Test: The model answered.") and saves the key encrypted.
- Documents and Sidekick: a folder was registered and indexed; Sidekick answered with the citation "[1] plan.txt:1-3" quoting "The Lisbon office opens on 3 March 2027." `x-ai/shots/ai14-sidekick.txt` sha256 `7bd2c542563c221e782b8081c77c2361e16e819bcf9f68d7d7f0ab216cb1d7a2` (The one-click "Show the passage" check was run on the arm64 deb.)
- Reminder ("Remind me tomorrow at 15:30 to call the bank") is set for the user's local 15:30; quiet hours 22:00–07:00 are set.
- Restart: quit by closing the launcher window (no process or listener remains), relaunch, Start & open: reminder, quiet hours, agents, folder place, approvals, installed app and model are all kept; folder access is confirmed again by design ("You confirm each time you start the app"). `x-ai/shots/ai-r-today.txt` sha256 `9f521e8155de1ac02fe19e484050842d7d07b584989db349ae8eba86074e5cbb`; `x-ai/shots/ai-r-notif.txt` sha256 `1396dabc3bd4bdb874f2fe7d0297e71b000e4191fcbc124ec45efe965388305a`
- Upgrade (replacing the 0.1.11 GA AppImage file with this one; the 0.1.11 file's sha256 equals the GA release's published digest): the reminder, the agent created in 0.1.11 and the folder place are kept. The reminder that 0.1.11 misparsed as 09:00 UTC is kept with an honest note: "An earlier version of the app set this as 09:00 UTC. If you meant that hour on your own clock, mark it done and set it again." Quiet hours show '—' after the upgrade. `x-ai-up/shots/u12-today.txt` sha256 `73f2f2ac52145b087491034809f4e6d1e2314e16b2fe965546f000b52fc33162`; `x-ai-up/shots/u13-notif.txt` sha256 `7a235420674dfa7e61e088968efb8946af9473558e13d1f2e07359dd8b4af691`; `x-ai-up/shots/u14-agents.txt` sha256 `3314fd4b41e4d3b75228e016d62af3e06de9bd2170b34c12b0432c661f4e4545`; `x-ai-up/shots/u15-folders.txt` sha256 `41d9b94a1ddd9987356260c5e4a8abf464e77dbce8ce497afac159567f9e2f22`
  - This is not a loss caused by 0.1.12: 0.1.11 keeps quiet hours only in the browser page's storage, so they survive a page reload but are already lost on 0.1.11's own restart (new port, new origin). 0.1.12 keeps them across restarts. Not logged as a finding. (Shown on the aarch64 AppImage audit's 0.1.11 run.)
- Removal (deleting the AppImage file after quitting): the program files are gone; `~/.local/share/io.redevops.agentic-apps`, `~/.local/share/io.redevops.agentic-apps.r0prime`, `~/.local/state/io.redevops.agentic-apps` (with the agent token files) and the keyring item remain, and nothing in the app says so (L-4). `x-ai/rm-leftovers.txt` sha256 `70b29ec06c036c4d1a5a1f246841c797a852cbdc79c55be0164ce8e98d09bd70`

## 5. Authority (both directions)

Agents: `qa-agent`, connected on the browser Agents page with apps.use, apps.install and apps.records.write; `qa-launcher-agent`, connected in the launcher (read-only by design). Calls go through the app's own rails-mcp helper with `common/mcp_call.py`; the helper reads the token file itself.

- Tool lists match the grants exactly: qa-agent is offered apps_list, apps_get, apps_state_add, apps_state_update, apps_request_install, apps_request_status (no apps_state_list, which needs apps.records.read); the launcher agent is offered only projects, missions and sources reads. `x-ai/m-list-agent-69cb90bdddee.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`; `x-ai/m-list-agent-2ecaf2b98625.txt` sha256 `bae9278afe43892da72d17723822add230ed01b1fb23bbb951c1fd65f5921a26`
- Inside a grant, no new prompt: apps_state_add on an installed app (grant **apps.records.write**) saved the record at once; Approvals shows "Nothing is waiting" and the app page shows "Visit on Monday at 10:00 — qa-agent". `x-ai/m-state-add.json` sha256 `cc3325fd6040da53105d4ea030f8ee3474a3d55295a15e34955d82d16eae87e1`; `x-ai/shots/au4-approvals-after-write.txt` sha256 `7ec1c9602a34b9bf81a943551adc9605f6930ce91403b3e6f8bfd6ce33c73b47`; `x-ai/shots/au6-visit-notes.txt` sha256 `28bf1d2b7cc28986bbfc9b8f87a12019bb0038b5846d29f9aef74afb1b35e55b`
- Proposal, by design held for a person (owner rule: apps.install authorizes only a proposal): apps_request_install returned state pending with an approval link. The review says "requested as (the agent's own words)", "What approving does: Installs this definition for the tenant local. It gives no agent any permission and changes nothing in any other application." and "An agent needs these permissions to use it (installing grants none)". Approve gave "Done and verified — Verified by reading it back yes — Record qa-visit-notes@1". `x-ai/m-propose.json` sha256 `7961873f998f1c4211251bd67573586aa009b0ef145d1693928aee912e3460d5`; `x-ai/shots/au3-approved.txt` sha256 `24c45c5bf65c938fb45b100d20f53d9f6565a4094b415ef2ae27861b54a76bad`
- Outside a grant, refused: qa-agent's apps_state_list and the launcher agent's apps_request_install both return "unknown tool …: this agent is not offered that capability"; nothing reached Approvals. `x-ai/m-state-list-denied.json` sha256 `4d1c56ba2c61d14c44ff4cf11c147056fac15a5e65c37cb7b46cf64716951a61`; `x-ai/m-launcher-propose-denied.json` sha256 `cb2e7f1012c17ef0b45fc6b3a21fe3f8f247f513c138ae7f8d25f8288203e26e`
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
| Projects UI bundle v0.5.21+136ca358 | shipped | frozen `agentic_os/projects_ui/`: `.pinned-sha256` `5ffb037c…`, `index.html` `f37f69bf…` (equals the lock), `assets/index-CIc4SrCP.js` `ce22da18d845ac65bf6b7833fd8e0f5d79f8c28413cad9db12c64e0288a7d63a`, `assets/index-COFW0FN6.css` `4d682649523c69cb7b806622f3c00be0cc9f3dd69ff39a8cea2ad0c14f78bb72`, `assets/mockDashboards-Lw4QGbeP.js` `6959df5eb1bdc38bbd3eb77e354093ab5c9e11ae514ad1298d96f21215245e08`; served assets have the same hashes (`x-ai/pm-served-assets.txt` sha256 `31895a09508bb5d1caa1434d7da6b4ed6e5eac6a988fb961b06bd4f6fb30d034`); the served `index.html` differs only by the injected local-capability shim; About pin `v0.5.21+136ca358` |
| Interactive components in the served bundle | shipped (inert) | `assets/index-CIc4SrCP.js` (the single app chunk; the interactive components are bundled into it) contains `aos.interactive-view/v1` (2), `/api/products/interactive/` (1), `interactive_view` (10) (`x-ai/pm-served-markers.txt` sha256 `786744814da32301264d521034d7ee8d8529f478c196eaa09f562846ad54d068`) |
| Interactive-view endpoints | present, disabled | module `agentic_os.products.routes` (routes `/api/products`, `/api/products/interactive/{view_id}`, product action decisions) and `agentic_os.products.interactive` (`aos.interactive-view/v1`, 'View unavailable or revised') are in the frozen archive; `agentic_os.projects_api` mounts them only with a products registry, which the desktop sidecar does not set; on the running app `/api/products` and `/api/products/interactive/…` answer 404 with a session (`x-ai/pm-routes-session.txt` sha256 `c45a74488829371fb25b3a7356b9a1cdba42a739aad4178cc781a3fa13d623f2`) |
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
| L-4 | minor | open | Removing the app leaves all user data, agent token files and the keyring item, and nothing in the app says so (the Retention text says everything is deleted with the app's data) | x-ai/rm-leftovers.txt sha256 70b29ec06c036c4d1a5a1f246841c797a852cbdc79c55be0164ce8e98d09bd70 |
| L-8 | cosmetic | open | Search box shows the macOS shortcut hint (⌘K) on Linux | x-ai/shots/ai-r-agents.txt sha256 cef30d9c906d58837deee68bed1c92ab0456af2e96940cdedec383dbfec2f36f |
| L-9 | cosmetic | open | 'N of 4 left' above five numbered setup steps | x-ai/shots/ai-r-today.txt sha256 9f521e8155de1ac02fe19e484050842d7d07b584989db349ae8eba86074e5cbb |
| L-10 | cosmetic | open | Launcher line 'Release, release line r0-prime.' | x-ai/shots/ai01-wx1-nothing.png sha256 f7c41fe08b5da7ade9a59ebd84e047075f9d4ebb4f5067a5c59b258beb8478f2 |
| L-12 | cosmetic | open | Other product names: keyring item 'rAIls Apps credential store key', launcher check header 'ReDevOps — device readiness', sign-in tab title | x-ai/shots/ai01-wx1-nothing.png sha256 f7c41fe08b5da7ade9a59ebd84e047075f9d4ebb4f5067a5c59b258beb8478f2 |
| L-13 | minor | open | After the app quits, its open page shows contradictory banners: 'This page keeps trying and refreshes by itself when the app answers again' and 'this page cannot reconnect on its own' (as DMG MI-2) | x-ai-up/shots/launch-154819.png sha256 162cd52513883cebe3889b0a1741d23efe70349c1274135a9496949094c738df |
| L-14 | minor | open | Launcher AI agents list prefixes every agent's grants with 'May read:', also for write and install grants ('May read: apps.use, apps.install, apps.records.write'); the grant names are exact and the browser Agents page describes each truthfully | x-ai/shots/ai22-agents.png sha256 9361e769e41cef562de7022e9d6b8dbd9fe399c3efb03304274c15fe7289ca22 |
| L-15 | minor | open | The AppImage needs the host's libEGL (libegl1, present on a stock Ubuntu desktop) and, without it, exits silently when started from the menu or file manager: no window and no message, only 'libEGL.so.1: cannot open shared object file' on stderr | x-ai/egl-missing.txt sha256 8ae84d6ae6c662eba9aa9a010872ef155312a39890af68921ec1e851201102b8 |

New in this audit: L-13, L-14, L-15. L-14 is classed Minor rather than Major because the grant names shown are exact (`apps.records.write`, `apps.install`) and the browser Agents page, where such grants are given, describes each truthfully; only the launcher's verb understates them.

## 9. Harness defects

Not counted as findings.

| ID | What | Handling |
|---|---|---|
| H-1 | the amd64 VM base lacked xdg-utils, so session.sh could not set the default browser | installed xdg-utils (on every Ubuntu desktop); session rerun |
| H-2 | the amd64 VM base lacked libegl1, which every Ubuntu desktop has; the product's silent failure without it is finding L-15 | installed libegl1 after recording the failure; audit continued on the same bytes |
| H-3 | the 0.1.11 GA launcher could not open its file:// launch page in snap Firefox (a property of the old version) | opened a copy of the launch page to sign in to 0.1.11 |

## 10. Not covered

- Interactive views: not exercisable on the desktop edition (section 6).
- Automated accessibility checking: the Linux harness has none; only a keyboard pass was done.
- Real hosted model providers and real accounts: stand-ins only, by the harness rules.
- Wayland and GNOME Shell sessions: the session is XFCE on Xvfb (X11).
- Model error paths, the no-session-bus case, Source health and About / Legal pages were run on the arm64 deb only (same launcher and UI bytes).
- WX-1 with the keyring locked (run and passed on both debs).
- Native x86_64 hardware and GPU: the VM is emulated, with software rendering.
