# Real-build UI audit: Agentic Apps R0-prime_0.1.12_aarch64.AppImage (Linux AppImage, arm64 (aarch64))

| | |
|---|---|
| Installer | `Agentic Apps R0-prime_0.1.12_aarch64.AppImage` |
| sha256 | `17dbc8264bb10e0341b4b518888e72b069d48f394a6e6430d8c61f928396079e` |
| Origin | native-packaging run 52722704694 on release/0.6.0 at the freeze commit, `release_state=release`; artifact `redevops-ubuntu-24.04-arm`. These unsigned Linux packages are the final release bytes. |
| Release | r0prime-v0.1.13, desktop 0.1.12 (the rebuild: main plus fixes, frozen in PR #1328) |
| Source commit | `20c9a0cf75ac8667a512cab0c01037344139a4ad` (tree `0e6d98f2cdc4514739303afc8d960c4f5126c9f2`, 0 dirty files) |
| Auditor | independent agent (Claude). Independent human review was not available this cycle. |
| Harness | `packaging/acceptance/ui_audit` at main `a50635ed`, run from a clean checkout mounted read-only in the VM (its Linux drivers equal main at the time of writing) |
| Result | WX-1 and WX-2 pass. No Blocker and no Major. 7 open findings (Minor and Cosmetic). |

## 1. Build identity (from the installed bytes)

The About record shipped in the package (`Licenses/about.json`, schema `redevops.about/1`) reads, before any audit step:
`release_state` release, platform `linux-arm64`, source commit `20c9a0cf…`, tree `0e6d98f2…`, dirty files 0, version 0.1.12, UI bundle pin `v0.5.21+136ca358` (artifact sha256 `ede07fe7612927f6aeeadb5f83560ca6d49940c70e7de34606952f6e31e3a0c6`), notices 451 components. The launcher's About / Legal shows build Release and commit `20c9a0cf`.

Binaries: binaries read from the AppImage's own FUSE mount while it ran: agentic-r0prime `2616a7dc…`, rails-mcp `a8d152ac…`, redevops-sidecar `edcebd62…` (bundling patches the ELF headers, so they differ from the deb; the frozen archive inside the sidecar has the same UI files and modules).

Install evidence: `a-ai/install.txt` sha256 `aa0b6b9c714298796a9600c64451f7e2467d8450ce1e6316c4c0451f8f2ff36a`.

## 2. Environment

- A clean Lima VM cloned from a fresh base for this audit: Ubuntu 24.04.5 LTS, kernel 6.8, Apple Virtualization (vz), native arm64.
- Session from `linux/session.sh`: XFCE 4.18 on Xvfb, a systemd user bus, the real gnome-keyring 46.1 Secret Service with a login collection and the gcr prompter, snap Firefox 162.0.2 as the default browser, xdg-utils.
- Placed in `~/Applications`, made executable and started directly, as a user does from the file manager. It ran with its own static-pie runtime on fuse3; libfuse2 is not installed and was not needed.
- Model servers are local stand-ins (`common/standin_model.py`): a keyed one on 127.0.0.1:18443 whose dummy key lives in a file outside the evidence folder (logged only by fingerprint) and, on the upgrade VM of the arm64 deb, a keyless one answering as Ollama on 127.0.0.1:11434. No hosted model, account or real credential was used.
- `scratch_instance` is false: the app instance is the normal per-user one on a clean machine, with the real Secret Service.

Evidence passes: `a-ai` (clean VM: first start, journeys, authority, packaging, restart, removal) and `a-ai-up` (same VM wiped: 0.1.11 GA AppImage, then 0.1.12). Each pass folder has a `SHA256SUMS` from `common/evidence_index.py`, run inside the VM with the dummy key and the agent token files still present as `--secret-file`; it found no secret and no unredacted launch code. Screenshots and raw evidence are not committed; paths below are relative to the evidence root.

## 3. Retests

### WX-1 (launcher › Check this device, the llm row)

- Nothing configured: "No LLM configured. Recommended free option: Groq …" appears only in this state. PASS. `a-ai/shots/ai01-check-device.png` sha256 `675d17707c1b7a6ea6f741d083d70c96b3fc2874d1483e3df5dc792f8cea96b5`
- Keyed model authorized and in use: "llm : qa-keyed-1 at http://127.0.0.1:18443, chosen in Settings › Models; it answers your questions. key: saved, encrypted, with this app's other keys; it can be read now. The key that unlocks them is in your desktop's keyring (Secret Service), in an item that belongs to this app." PASS. `a-ai/shots/ai20-wx1-keyed.png` sha256 `ba962ac4819b013a7b2a8269bfe4ae4cd41b9c330504d5a02253d43d287afa6f`
- Keyring locked: not re-run on this installer (same launcher code; run on both debs, where it passes).
- No key material appears in the launcher, the pages, the page texts or the logs (the evidence index scan with the dummy key found none).

### WX-2 (launcher › AI agents › Connect)

"Connected: qa-launcher-agent. It may read: projects.read, missions.read, sources.read. It stops working in 30 days. Copy the settings for your client: they hold no credential, only where the agent's private token file is on this device and the helper that reads it." The settings show only `command` (the app's rails-mcp helper) and `RAILS_TOKEN_FILE`; the token file is never shown (mode 600 where listed). PASS. `a-ai/shots/ai23b-connect.png` sha256 `24b7f0cb7753682b89e534d65cce37efe6f3ab1115e2612d0c5257892ce315f5`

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
- Documents and Sidekick: a folder was registered and indexed; Sidekick answered with the citation "[1] plan.txt:1-3" quoting "The Lisbon office opens on 3 March 2027." `a-ai/shots/ai14-sidekick.txt` sha256 `5f80c43c09050140ffe9edf76174a0348a2cf98b4f0daafaf226550edef69809` (The one-click "Show the passage" check was run on the arm64 deb.)
- Reminder ("Remind me tomorrow at 15:30 to call the bank") is set for the user's local 15:30; quiet hours 22:00–07:00 are set.
- Restart: quit by closing the launcher window (no process or listener remains), relaunch, Start & open: reminder, quiet hours, agents, folder place, approvals, installed app and model are all kept; folder access is confirmed again by design ("You confirm each time you start the app"). `a-ai/shots/ai-r-today.txt` sha256 `f8ea2e6524257c3ba32965fd19cd29ec4ccde8885f2f1a51c0f9e82b59815a70`; `a-ai/shots/ai-r-notif.txt` sha256 `ec4cc09ea1890cdd9250d7453f7f4ac45230271e811dd32f4c578d6fba1008c1`
- Upgrade (replacing the 0.1.11 GA AppImage file with this one; the 0.1.11 file's sha256 equals the GA release's published digest): the reminder, the agent created in 0.1.11 and the folder place are kept. The reminder that 0.1.11 misparsed as 09:00 UTC is kept with an honest note: "An earlier version of the app set this as 09:00 UTC. If you meant that hour on your own clock, mark it done and set it again." Quiet hours show '—' after the upgrade. `a-ai-up/shots/u12-today.txt` sha256 `16460eb659f75dfad6a6d1fa20dd3beab84017b4221e6fc1ced198cb25672fe4`; `a-ai-up/shots/u13-notif.txt` sha256 `155d6f77df662585bf21b0a01c3b93852e83993fd5714cb6ddff3b133e03a11f`; `a-ai-up/shots/u14-agents.txt` sha256 `c3cf09bb11da666da5ad6fc8d75915742e33919b9b5e73862e475796a20b51ce`; `a-ai-up/shots/u15-folders.txt` sha256 `d4e11d1cb3fe447698653b1ff68f925b0589bf5d735c5a893579d5b729d6e399`
  - This is not a loss caused by 0.1.12: 0.1.11 keeps quiet hours only in the browser page's storage, so they survive a page reload but are already lost on 0.1.11's own restart (new port, new origin). 0.1.12 keeps them across restarts. Not logged as a finding. `a-ai-up/shots/u2-quiet.txt` sha256 `a5d6983d72726d023f5af3131024ec557b015d653af47b60907681cb685ee304` (0.1.11, page reload: kept); `a-ai-up/shots/u3-quiet.txt` sha256 `4a41c95563ea98b59bf5a8f2111a0ecf3b9e6886bf03b9260c90f09396d7e96e` (0.1.11, its own restart: lost)
- Removal (deleting the AppImage file after quitting): the program files are gone; `~/.local/share/io.redevops.agentic-apps`, `~/.local/share/io.redevops.agentic-apps.r0prime`, `~/.local/state/io.redevops.agentic-apps` (with the agent token files) and the keyring item remain, and nothing in the app says so (L-4). `a-ai/rm-leftovers.txt` sha256 `69bf4587d01d2d43fa06c60534b067c98d8421825756339e2dc8c61381eba53b`

## 5. Authority (both directions)

Agents: `qa-agent`, connected on the browser Agents page with apps.use, apps.install and apps.records.write; `qa-launcher-agent`, connected in the launcher (read-only by design). Calls go through the app's own rails-mcp helper with `common/mcp_call.py`; the helper reads the token file itself.

- Tool lists match the grants exactly: qa-agent is offered apps_list, apps_get, apps_state_add, apps_state_update, apps_request_install, apps_request_status (no apps_state_list, which needs apps.records.read); the launcher agent is offered only projects, missions and sources reads. `a-ai/m-list-agent-743a65bd839e.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`; `a-ai/m-list-agent-6b6d21544bf6.txt` sha256 `bae9278afe43892da72d17723822add230ed01b1fb23bbb951c1fd65f5921a26`
- Inside a grant, no new prompt: apps_state_add on an installed app (grant **apps.records.write**) saved the record at once; Approvals shows "Nothing is waiting" and the app page shows "Visit on Monday at 10:00 — qa-agent". `a-ai/m-state-add.json` sha256 `a83e5bd1527e0e90cd4cb8672a5b04d4a55ff4610415eeeb17887125ce6bc665`; `a-ai/shots/au4-approvals-after-write.txt` sha256 `10e0d5ee0f9d360e23c33f67a25d435a70bcecd755a1309edb1826cc1d74e594`; `a-ai/shots/au6-visit-notes.txt` sha256 `5da296b080e7975bf20fb8eda176fbd0b1f209421e1a4851a7cbd70107f173ae`
- Proposal, by design held for a person (owner rule: apps.install authorizes only a proposal): apps_request_install returned state pending with an approval link. The review says "requested as (the agent's own words)", "What approving does: Installs this definition for the tenant local. It gives no agent any permission and changes nothing in any other application." and "An agent needs these permissions to use it (installing grants none)". Approve gave "Done and verified — Verified by reading it back yes — Record qa-visit-notes@1". `a-ai/m-propose.json` sha256 `25b305e20f955a0fe738cf30e161730693915e1224a3906c9323cc6391fd4b89`; `a-ai/shots/au2-review.txt` sha256 `0f3ee927a5623d1f10902d17907d5e40411db87404751f49e0b1cbd58f0c2540`; `a-ai/shots/au3-approved.txt` sha256 `1142c4cbda4febfe70286e20648b0fb42b453abd29e917b2950e5e63fc0967d3`
- Outside a grant, refused: qa-agent's apps_state_list and the launcher agent's apps_request_install both return "unknown tool …: this agent is not offered that capability"; nothing reached Approvals. `a-ai/m-state-list-denied.json` sha256 `4d1c56ba2c61d14c44ff4cf11c147056fac15a5e65c37cb7b46cf64716951a61`; `a-ai/m-launcher-propose-denied.json` sha256 `cb2e7f1012c17ef0b45fc6b3a21fe3f8f247f513c138ae7f8d25f8288203e26e`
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
| Projects UI bundle v0.5.21+136ca358 | shipped | frozen `agentic_os/projects_ui/`: `.pinned-sha256` `5ffb037c…`, `index.html` `f37f69bf…` (equals the lock), `assets/index-CIc4SrCP.js` `ce22da18d845ac65bf6b7833fd8e0f5d79f8c28413cad9db12c64e0288a7d63a`, `assets/index-COFW0FN6.css` `4d682649523c69cb7b806622f3c00be0cc9f3dd69ff39a8cea2ad0c14f78bb72`, `assets/mockDashboards-Lw4QGbeP.js` `6959df5eb1bdc38bbd3eb77e354093ab5c9e11ae514ad1298d96f21215245e08`; served assets have the same hashes (`a-ai/pm-served-assets.txt` sha256 `31895a09508bb5d1caa1434d7da6b4ed6e5eac6a988fb961b06bd4f6fb30d034`); the served `index.html` differs only by the injected local-capability shim; About pin `v0.5.21+136ca358` |
| Interactive components in the served bundle | shipped (inert) | `assets/index-CIc4SrCP.js` (the single app chunk; the interactive components are bundled into it) contains `aos.interactive-view/v1` (2), `/api/products/interactive/` (1), `interactive_view` (10) (`a-ai/pm-served-markers.txt` sha256 `786744814da32301264d521034d7ee8d8529f478c196eaa09f562846ad54d068`) |
| Interactive-view endpoints | present, disabled | module `agentic_os.products.routes` (routes `/api/products`, `/api/products/interactive/{view_id}`, product action decisions) and `agentic_os.products.interactive` (`aos.interactive-view/v1`, 'View unavailable or revised') are in the frozen archive; `agentic_os.projects_api` mounts them only with a products registry, which the desktop sidecar does not set; on the running app `/api/products` and `/api/products/interactive/…` answer 404 with a session (`a-ai/pm-routes-session.txt` sha256 `c45a74488829371fb25b3a7356b9a1cdba42a739aad4178cc781a3fa13d623f2`) |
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
| L-4 | minor | open | Removing the app leaves all user data, agent token files and the keyring item, and nothing in the app says so (the Retention text says everything is deleted with the app's data) | a-ai/rm-leftovers.txt sha256 69bf4587d01d2d43fa06c60534b067c98d8421825756339e2dc8c61381eba53b |
| L-8 | cosmetic | open | Search box shows the macOS shortcut hint (⌘K) on Linux | a-ai/shots/ai-r-agents.txt sha256 e017d75aaf852c89a617fe39e72d005b9eb8db26e57a249270a8cd02191672e3 |
| L-9 | cosmetic | open | 'N of 4 left' above five numbered setup steps | a-ai/shots/ai-r-today.txt sha256 f8ea2e6524257c3ba32965fd19cd29ec4ccde8885f2f1a51c0f9e82b59815a70 |
| L-10 | cosmetic | open | Launcher line 'Release, release line r0-prime.' | a-ai/shots/ai20-wx1-keyed.png sha256 ba962ac4819b013a7b2a8269bfe4ae4cd41b9c330504d5a02253d43d287afa6f |
| L-12 | cosmetic | open | Other product names: keyring item 'rAIls Apps credential store key', launcher check header 'ReDevOps — device readiness', sign-in tab title | a-ai/shots/ai20-wx1-keyed.png sha256 ba962ac4819b013a7b2a8269bfe4ae4cd41b9c330504d5a02253d43d287afa6f |
| L-13 | minor | open | After the app quits, its open page shows contradictory banners: 'This page keeps trying and refreshes by itself when the app answers again' and 'this page cannot reconnect on its own' (as DMG MI-2) | a-ai/shots/ai30-restart-start.png sha256 ac04ea24cb56ce07b947847845ec91e09d6c66718ea6f9b978531bf181c67e04 |
| L-14 | minor | open | Launcher AI agents list prefixes every agent's grants with 'May read:', also for write and install grants ('May read: apps.use, apps.install, apps.records.write'); the grant names are exact and the browser Agents page describes each truthfully | a-ai/shots/ai22-agents.png sha256 9c259c19043e4940ba35bd3f5ef38ece2aec91ded42394ce68b05add57fde0ad |

New in this audit: L-13, L-14. L-14 is classed Minor rather than Major because the grant names shown are exact (`apps.records.write`, `apps.install`) and the browser Agents page, where such grants are given, describes each truthfully; only the launcher's verb understates them.

## 9. Harness defects

Not counted as findings.

| ID | What | Handling |
|---|---|---|
| H-1 | auditor clicked the launcher at stale coordinates (window placed lower than expected, or still minimized), so two clicks missed | re-read the window position from a screenshot; clicks redone |
| H-2 | auditor passed the AppImage path with spaces to launch.sh unquoted on one relaunch | quoted; relaunched |
| H-3 | secret-tool is not installed on the VM base, so the auditor's keyring clean-up before the upgrade test did nothing | deleted the app's item through the Secret Service D-Bus API (no secret read) and restarted the upgrade test from a clean state |
| H-4 | the 0.1.11 GA launcher could not open its file:// launch page in snap Firefox (a property of the old version) | opened a copy of the launch page to sign in to 0.1.11 |

## 10. Not covered

- Interactive views: not exercisable on the desktop edition (section 6).
- Automated accessibility checking: the Linux harness has none; only a keyboard pass was done.
- Real hosted model providers and real accounts: stand-ins only, by the harness rules.
- Wayland and GNOME Shell sessions: the session is XFCE on Xvfb (X11).
- Model error paths, the no-session-bus case, Source health and About / Legal pages were run on the arm64 deb only (same launcher and UI bytes).
- WX-1 with the keyring locked (run and passed on both debs).
