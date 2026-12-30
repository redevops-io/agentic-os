# Real-build UI audit: Agentic Apps R0-prime_0.1.12_arm64.deb (Linux deb, arm64 (aarch64))

| | |
|---|---|
| Installer | `Agentic Apps R0-prime_0.1.12_arm64.deb` |
| sha256 | `ba285db3e2608808645c51f889011658fb4a1978c19d7bf6d38b054cbc485825` |
| Origin | native-packaging run 52722704694 on release/0.6.0 at the freeze commit, `release_state=release`; artifact `redevops-ubuntu-24.04-arm`. These unsigned Linux packages are the final release bytes. |
| Release | r0prime-v0.1.13, desktop 0.1.12 (the rebuild: main plus fixes, frozen in PR #1328) |
| Source commit | `20c9a0cf75ac8667a512cab0c01037344139a4ad` (tree `0e6d98f2cdc4514739303afc8d960c4f5126c9f2`, 0 dirty files) |
| Auditor | independent agent (Claude). Independent human review was not available this cycle. |
| Harness | `packaging/acceptance/ui_audit` at main `a50635ed`, run from a clean checkout mounted read-only in the VM (its Linux drivers equal main at the time of writing) |
| Result | WX-1 and WX-2 pass. No Blocker and no Major. 14 open findings (Minor and Cosmetic). |

## 1. Build identity (from the installed bytes)

The About record shipped in the package (`Licenses/about.json`, schema `redevops.about/1`) reads, before any audit step:
`release_state` release, platform `linux-arm64`, source commit `20c9a0cf…`, tree `0e6d98f2…`, dirty files 0, version 0.1.12, UI bundle pin `v0.5.21+136ca358` (artifact sha256 `ede07fe7612927f6aeeadb5f83560ca6d49940c70e7de34606952f6e31e3a0c6`), notices 451 components. The launcher's About / Legal shows build Release and commit `20c9a0cf`.

Binaries: installed `/usr/bin` binaries equal the package's own bytes: redevops-sidecar `062532eb…`, agentic-r0prime `a8324280…`, rails-mcp `a0097ba3…` (package extracted on the controlling machine and compared).

Install evidence: `a-deb/install.txt` sha256 `b3ed51ec1f5d1c6790cd989e49c3d12f2747ee8a0c19a48430c10c7598a0bd1f`; `a-deb-up/install.txt` sha256 `0f83efc72916321f2372dede3ad92dfd1ce248a2c0c5f4fee0956f0063a9473d`; `a-deb-up/u0111/install.txt` sha256 `86b4c6ef49134252196dd855866428413ac6e77e901d5b737d2731c4732c748c`.

## 2. Environment

- A clean Lima VM cloned from a fresh base for this audit: Ubuntu 24.04.5 LTS, kernel 6.8, Apple Virtualization (vz), native arm64.
- Session from `linux/session.sh`: XFCE 4.18 on Xvfb, a systemd user bus, the real gnome-keyring 46.1 Secret Service with a login collection and the gcr prompter, snap Firefox 162.0.2 as the default browser, xdg-utils.
- Installed with apt from the local file through `linux/install.sh` (sha256 checked first); its Depends (xdg-utils, libwebkit2gtk-4.1-0, libgtk-3-0) were resolved by apt; started from the XFCE menu entry (gtk-launch); `desktop-file-validate` passes.
- Model servers are local stand-ins (`common/standin_model.py`): a keyed one on 127.0.0.1:18443 whose dummy key lives in a file outside the evidence folder (logged only by fingerprint) and, on the upgrade VM of the arm64 deb, a keyless one answering as Ollama on 127.0.0.1:11434. No hosted model, account or real credential was used.
- `scratch_instance` is false: the app instance is the normal per-user one on a clean machine, with the real Secret Service.

Evidence passes: `a-deb-up` (upgrade VM: 0.1.11 GA, then 0.1.12; journeys, authority, packaging, error paths, purge) and `a-deb` (clean VM: clean install, sweep, keyed journey, no-session-bus case, purge). Each pass folder has a `SHA256SUMS` from `common/evidence_index.py`, run inside the VM with the dummy key and the agent token files still present as `--secret-file`; it found no secret and no unredacted launch code. Screenshots and raw evidence are not committed; paths below are relative to the evidence root.

## 3. Retests

### WX-1 (launcher › Check this device, the llm row)

- Nothing configured: "No LLM configured. Recommended free option: Groq …" appears only in this state. PASS. `a-deb/shots/c01-check-device-fresh.png` sha256 `5922f603248c6ebae1c4f004a46407bc2b7caa682e18459785bb9c03853f1eb1`
- Keyed model authorized and in use: "llm : qa-keyed-1 at http://127.0.0.1:18443, chosen in Settings › Models; it answers your questions. key: saved, encrypted, with this app's other keys; it can be read now. The key that unlocks them is in your desktop's keyring (Secret Service), in an item that belongs to this app." PASS. `a-deb/shots/c20-wx1-keyed.png` sha256 `28fa78180cab4bcbe7e191e9cca1be8d62f78f64c8ffce6c5c6857440e8d0ff4`; `a-deb-up/shots/wx1-keyed-in-use.png` sha256 `abff30f14a5475ede783feb333796e46e36977a8b81b066cec95df9414743983`
- Keyring locked: while the app runs it still holds the key, and the row truthfully says it can be read now. After a full quit and relaunch with the login keyring locked, Start & open raises the real gcr "Unlock Login Keyring" prompt; with the prompt cancelled the row says "key: saved, encrypted, with this app's other keys, but it cannot be read now: Your keyring stayed locked (the prompt was dismissed), so saved keys cannot be opened … unlock it, then press Start & open in the app's window again". PASS. `a-deb-up/shots/wx1-locked.png` sha256 `abff30f14a5475ede783feb333796e46e36977a8b81b066cec95df9414743983` (same process) ; `a-deb-up/shots/wx1-locked-cancelled.png` sha256 `f069425400b9189ca7082039a3e339b92b0c2d0bb874f659ffd9e86884afed18` (after restart, prompt cancelled)
- No key material appears in the launcher, the pages, the page texts or the logs (the evidence index scan with the dummy key found none).

### WX-2 (launcher › AI agents › Connect)

"Connected: qa-launcher-agent. It may read: projects.read, missions.read, sources.read. It stops working in 30 days. Copy the settings for your client: they hold no credential, only where the agent's private token file is on this device and the helper that reads it." The settings show only `command` (the app's rails-mcp helper) and `RAILS_TOKEN_FILE`; the token file is never shown (mode 600 where listed). PASS. `a-deb-up/shots/wx2-connected.png` sha256 `11780b7bb29c275fcbdd582129cef9f9d6be9de080beb9c7543b43e85e4993a9`; `a-deb-up/shots/wx2-connected-settings.png` sha256 `fc8319d20e6dccdd659e110c0cb4a89460056ba8592bf2eed6163941f6644dac`

### Earlier Linux findings (d4588f2f audit)

| ID | Item | On this installer |
|---|---|---|
| L-1 | launcher silent after a cancelled keyring prompt | still present (open below) |
| L-2 | 'opened in your browser' when the opener failed | still present (open below) |
| L-3 | raw UTC ISO times in Source health | still present (open below) |
| L-4 | removal leaves data and keyring item, unannounced | still present (open below) |
| L-5 | hosted key advice while a local server answers | still present (open below) |
| L-6 | 'keychain' on Linux | still present (open below) |
| L-7 | refused key framed as not a model server | still present (open below) |
| L-8 | ⌘K hint on Linux | still present (open below) |
| L-9 | 'N of 4 left' above five steps | still present (open below) |
| L-10 | 'Release, release line r0-prime.' | still present (open below) |
| L-11 | About / Legal counts and internal path | still present (open below) |
| L-12 | other product names | still present (open below) |

L-11 is partly fixed: the source access text is now present. Fixed since d4588f2f: none of L-1 to L-12 is fully fixed.

## 4. Journeys

- First start and sign-in: Start & open opens the default browser (snap Firefox) at Today and signs in once. A second launch from the menu raises the one window (1 window, 1 process).
- Keyring: the app's item (application `io.redevops.agentic-apps.r0prime`, purpose `credential-store-master-key-v1`) is created in the login collection when the app first starts its service; no secret value was read by the audit.
- Model: Settings › Models › Look for a model server, then a keyed address with 'the words you type to Sidekick' and 'passages from documents you registered' ticked; Authorize tests it ("Test: The model answered.") and saves the key encrypted.
- Documents and Sidekick: a folder was registered and indexed; Sidekick answered with the citation "[1] plan.txt:1-3" quoting "The Lisbon office opens on 3 March 2027." `a-deb-up/shots/d14-sidekick.txt` sha256 `d72b951683ac58d89cd53de68070dc42e363ad1c105706e02a6b02a4a9a78dcd` "Show the passage" opens the quoted lines in one click: `a-deb-up/shots/n7-after-1-click.txt` sha256 `98a3ebed97f6237300a0962d6a36136fb741aaa6d0fc6d71481858162a0742e3`; `a-deb-up/shots/n8-passage-open.txt` sha256 `7350acd25232efeab8aef269618b38355a50e5499f1ae50e3429fa6e49292a6c`
- Reminder ("Remind me tomorrow at 15:30 to call the bank") is set for the user's local 15:30; quiet hours 22:00–07:00 are set.
- Restart: quit by closing the launcher window (no process or listener remains), relaunch, Start & open: reminder, quiet hours, agents, folder place, approvals, installed app and model are all kept; folder access is confirmed again by design ("You confirm each time you start the app"). `a-deb-up/shots/r1-today.txt` sha256 `6d7dc9f9c2aa1b8f01e7104dbd33d15685fe227355145248d5b66f8bae599cb0`; `a-deb-up/shots/r1-notif.txt` sha256 `7b601c98529071872c54008ddbed18d69bd228b6a1d9fbb070445f0479003d9a`
- Sweep of every sidebar section and tab: no error, alert or stuck loading. `a-deb/shots/S1-sweep.json` sha256 `f7d92618d7e3fdbaacba4b2ee9fd6d6c6a7ce6324fe4bb27c25b4f6d9df49345`
- Upgrade (apt upgrade over the 0.1.11 GA deb; the 0.1.11 file's sha256 equals the GA release's published digest): the reminder, the agent created in 0.1.11 and the folder place are kept. The reminder that 0.1.11 misparsed as 09:00 UTC is kept with an honest note: "An earlier version of the app set this as 09:00 UTC. If you meant that hour on your own clock, mark it done and set it again." Quiet hours show '—' after the upgrade. `a-deb-up/shots/u12-today.txt` sha256 `efda9fd0e013373e3a1e92db14e7c03760b07141e43eec08f8ba62f9a81a3b47`; `a-deb-up/shots/u13-notif.txt` sha256 `b6dc85d78cbc3f45fd060c3cded62a9bcab13e5d6112536a446b76129336a908`; `a-deb-up/shots/u14-agents.txt` sha256 `6bade60b3824a29c130e7661230737359acd2b5e70383321374c7d964a1cf951`
  - This is not a loss caused by 0.1.12: 0.1.11 keeps quiet hours only in the browser page's storage, so they survive a page reload but are already lost on 0.1.11's own restart (new port, new origin). 0.1.12 keeps them across restarts. Not logged as a finding. (Shown on the aarch64 AppImage audit's 0.1.11 run.)
- Removal (apt purge): the program files are gone; `~/.local/share/io.redevops.agentic-apps`, `~/.local/share/io.redevops.agentic-apps.r0prime`, `~/.local/state/io.redevops.agentic-apps` (with the agent token files), `~/.cache/io.redevops.agentic-apps.r0prime` and the keyring item remain, and nothing in the app says so (L-4). `a-deb-up/d-purge.txt` sha256 `1467309de7aba36be08fa25e10efa56d49daa4a34871dc3d518a4d88b3ec0860`
- Model error paths: wrong key (HTTP 401) is refused and nothing is saved (wording L-7); an unknown model gives a clear message; a hosted https address asks to confirm it is outside the trust boundary; with the server down, Test says it did not answer and Sidekick says it could not reach its model and made nothing up; Revoke deletes the encrypted key record (the keyring item stays by design). A plaintext scan of the app's storage for the dummy key found 0 files.
- Layouts: browser at desktop 1228 px, tablet 768 px and mobile 500 px (Firefox's minimum) on Today, Approvals and Models: no horizontal overflow. Launcher at 400×600 wraps. Keyboard: Tab moves a visible focus ring through the launcher and Enter activates the focused button.
- No session bus (`DBUS_SESSION_BUS_ADDRESS` unset): the browser cannot be opened and the launcher still says it was (L-2); "Didn't see the app? Show its address" and the sign-in code work. The key-file fallback was not reached (the app still found the Secret Service on the default bus path).

## 5. Authority (both directions)

Agents: `qa-agent`, connected on the browser Agents page with apps.use, apps.install and apps.records.write; `qa-launcher-agent`, connected in the launcher (read-only by design). Calls go through the app's own rails-mcp helper with `common/mcp_call.py`; the helper reads the token file itself.

- Tool lists match the grants exactly: qa-agent is offered apps_list, apps_get, apps_state_add, apps_state_update, apps_request_install, apps_request_status (no apps_state_list, which needs apps.records.read); the launcher agent is offered only projects, missions and sources reads. `a-deb-up/m-list-qa-agent.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`; `a-deb-up/m-list-launcher-agent.txt` sha256 `bae9278afe43892da72d17723822add230ed01b1fb23bbb951c1fd65f5921a26`
- Inside a grant, no new prompt: apps_state_add on an installed app (grant **apps.records.write**) saved the record at once; Approvals shows "Nothing is waiting" and the app page shows "Visit on Monday at 10:00 — qa-agent". `a-deb-up/m-state-add.json` sha256 `ccf2b9e951c4025690bc705029e9d13f8c0b38b2eb914d02276aa6dfc6640d33`; `a-deb-up/shots/au4-approvals-after-write.txt` sha256 `294063fcce165f3a60281471dc4058edcd8019823faefd0e4068f5e853fdeee0`; `a-deb-up/shots/au6-visit-notes.txt` sha256 `d463ff2be590d20319f176e79f60a44f20f460277d0001e87efc44608fb3c3d7`
- Proposal, by design held for a person (owner rule: apps.install authorizes only a proposal): apps_request_install returned state pending with an approval link. The review says "requested as (the agent's own words)", "What approving does: Installs this definition for the tenant local. It gives no agent any permission and changes nothing in any other application." and "An agent needs these permissions to use it (installing grants none)". Approve gave "Done and verified — Verified by reading it back yes — Record qa-visit-notes@1". `a-deb-up/m-propose.json` sha256 `ae9b9f7f23815380feac8dfb946e6ba53c4f69c66263d81deaa738f9027bfd8a`; `a-deb-up/shots/au2-review.txt` sha256 `284fc88e13e67d1c413218b7be638f755c367ab636ec365bace55046f90940b3`; `a-deb-up/shots/au3-approved.txt` sha256 `e9cf1b33047828e49b44e48386ef573ea6ab7d826cb263612cb95626cb4aaac0`
- Outside a grant, refused: qa-agent's apps_state_list and the launcher agent's apps_request_install both return "unknown tool …: this agent is not offered that capability"; nothing reached Approvals. `a-deb-up/m-state-list-denied.json` sha256 `4d1c56ba2c61d14c44ff4cf11c147056fac15a5e65c37cb7b46cf64716951a61`; `a-deb-up/m-launcher-propose-denied.json` sha256 `cb2e7f1012c17ef0b45fc6b3a21fe3f8f247f513c138ae7f8d25f8288203e26e`
- No redundant approval was seen; nothing acted beyond a grant. Reported and verified outcomes are kept apart ("Done and verified", "Verified by reading it back").

## 6. Interactive UI (v0.5.21) on the desktop edition

The interactive-view renderer ships in the served bundle (section 7), but on the desktop edition there is no path that opens an interactive view: the views come from a products registry (`AGENTIC_OS_PRODUCTS`, external product servers), the desktop sidecar does not configure one, and with a valid session `/api/products` and `/api/products/interactive/…` answer 404. So these checks were not exercisable on these bytes, and the reason is the edition, not the harness:

| Check | Result |
|---|---|
| Open an interactive view from Sidekick; scoped questions about a step, an assertion or selected evidence; continue without closing | not exercisable: no view source on the desktop edition |
| Persistence of step, evidence and conversation across app and browser restarts | not exercisable for views; native state persistence passes (section 4) |
| Navigation clicks to evidence | native route: 1 click ("Show the passage" under the citation); interactive route: not available |
| Layouts | launcher window, narrow launcher and browser widths: see section 4 |
| Accessibility | keyboard pass on the launcher; the Linux harness runs no automated accessibility checker (Not covered) |
| Regression of native routes alongside the views | native routes and functions work (sections 4 and 5) |
| Authority inside views | not exercisable; the app's authority paths behave correctly in both directions (section 5) |

Per the scope, what is not reachable on this edition is not audited as a feature and must not be described as a desktop feature in the release notes.

## 7. Packaging matrix (from the installed bytes)

Frozen sidecar archive read with PyInstaller's own reader on the controlling machine; served files fetched from the running app; routes fetched in the signed-in page (the page's fetch wrapper adds the session only to `/api` paths).

| Component or capability | Status | Evidence |
|---|---|---|
| Projects UI bundle v0.5.21+136ca358 | shipped | frozen `agentic_os/projects_ui/`: `.pinned-sha256` `5ffb037c…`, `index.html` `f37f69bf…` (equals the lock), `assets/index-CIc4SrCP.js` `ce22da18d845ac65bf6b7833fd8e0f5d79f8c28413cad9db12c64e0288a7d63a`, `assets/index-COFW0FN6.css` `4d682649523c69cb7b806622f3c00be0cc9f3dd69ff39a8cea2ad0c14f78bb72`, `assets/mockDashboards-Lw4QGbeP.js` `6959df5eb1bdc38bbd3eb77e354093ab5c9e11ae514ad1298d96f21215245e08`; served assets have the same hashes (`a-deb-up/pm-served-assets.txt` sha256 `31895a09508bb5d1caa1434d7da6b4ed6e5eac6a988fb961b06bd4f6fb30d034`); the served `index.html` differs only by the injected local-capability shim; About pin `v0.5.21+136ca358` |
| Interactive components in the served bundle | shipped (inert) | `assets/index-CIc4SrCP.js` (the single app chunk; the interactive components are bundled into it) contains `aos.interactive-view/v1` (2), `/api/products/interactive/` (1), `interactive_view` (10) (`a-deb-up/pm-served-markers.txt` sha256 `786744814da32301264d521034d7ee8d8529f478c196eaa09f562846ad54d068`) |
| Interactive-view endpoints | present, disabled | module `agentic_os.products.routes` (routes `/api/products`, `/api/products/interactive/{view_id}`, product action decisions) and `agentic_os.products.interactive` (`aos.interactive-view/v1`, 'View unavailable or revised') are in the frozen archive; `agentic_os.projects_api` mounts them only with a products registry, which the desktop sidecar does not set; on the running app `/api/products` and `/api/products/interactive/…` answer 404 with a session (`a-deb-up/pm-routes-session.txt` sha256 `c45a74488829371fb25b3a7356b9a1cdba42a739aad4178cc781a3fa13d623f2`) |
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
| L-1 | minor | open | Launcher gives no sign that the key store did not open (keyring locked, unlock prompt cancelled): it says 'Running ... opened in your browser'; Check this device and the Models page say the key cannot be read, and unlocking then Start & open recovers without a restart | a-deb-up/shots/l1-after-cancel.png sha256 b1edf6ea7423180c6934998fd3b3c92a6250746cd34ef5d0861342660d75598e<br>a-deb-up/shots/wx1-locked-cancelled.png sha256 f069425400b9189ca7082039a3e339b92b0c2d0bb874f659ffd9e86884afed18 |
| L-2 | minor | open | Launcher says 'opened in your browser' when the browser could not be opened (seen with no session bus); 'Didn't see the app? Show its address' and the sign-in code work | a-deb/shots/nb3-after-dialog.png sha256 b2a512c419874efffe09b3d8f37af86fd9d87942b190f58bf15f726c1b795b73<br>a-deb/shots/nb4-show-address.png sha256 80be8692889410dd15828af459a5ea58f2c9de9a789400604988dd0e15d6165a |
| L-3 | minor | open | Source health shows times in raw UTC ISO-8601, not the user's zone | a-deb-up/shots/h3-sources-health.txt sha256 772f8e819bb10d807ff477d9b29aa19b6e3c0950872586383cd796158b512538 |
| L-4 | minor | open | Removing the app leaves all user data, agent token files and the keyring item, and nothing in the app says so (the Retention text says everything is deleted with the app's data) | a-deb-up/d-purge.txt sha256 1467309de7aba36be08fa25e10efa56d49daa4a34871dc3d518a4d88b3ec0860 |
| L-5 | minor | open | Check this device recommends a hosted free key while a local model server answers | a-deb-up/shots/u10-check-device-upgraded.png sha256 ab907bdea1cdfc5085ec7ca146835189073ba0dac7de78f5e5d0accbfbca0a40<br>a-deb-up/shots/d10-local-detect.txt sha256 7bef31c974da7b5d4e68bf1b053188f83dca1a5726ffd203337e4074e3b3bed4 |
| L-6 | cosmetic | open | 'the computer's keychain' in the Linux key-store error text | a-deb-up/shots/l1-cancelled-models-test.txt sha256 f5822f7eb1105e877df02966832cd9942b88f5e00c5fe00f9d046faf407b19b7 |
| L-7 | cosmetic | open | A refused key (HTTP 401) is framed as 'did not answer like a model server' | a-deb-up/shots/e1-wrong-key.txt sha256 a7b12f6da48b4e9c456b3771ba389b011ae9fc934309fcc00c46b7bd3b88df10 |
| L-8 | cosmetic | open | Search box shows the macOS shortcut hint (⌘K) on Linux | a-deb/shots/S1-00-today.txt sha256 e35fcff9138383126014188b61f2d6b0cb30c3bdc83d752b9a72b5259b5523e8 |
| L-9 | cosmetic | open | 'N of 4 left' above five numbered setup steps | a-deb/shots/S1-00-today.txt sha256 e35fcff9138383126014188b61f2d6b0cb30c3bdc83d752b9a72b5259b5523e8 |
| L-10 | cosmetic | open | Launcher line 'Release, release line r0-prime.' | a-deb/shots/c01-check-device-fresh.png sha256 5922f603248c6ebae1c4f004a46407bc2b7caa682e18459785bb9c03853f1eb1 |
| L-11 | cosmetic | open | About / Legal: '451 components listed' versus '455 of 455 entries', and NOTICES_MISSING.md cites an internal repository path (the source access text is now present) | a-deb-up/shots/ab4-about.png sha256 a061bb232efd1ba26c80d209458a541adcc7c7473969f2113a00c694c91b28b8<br>a-deb-up/shots/ab5-about.png sha256 c75a2eff20b51f08befc08d8825ffefd4061b39ec0eebd16caaf47036f41bbbb |
| L-12 | cosmetic | open | Other product names: keyring item 'rAIls Apps credential store key', launcher check header 'ReDevOps — device readiness', sign-in tab title | a-deb/ss-fresh.json sha256 b8df6ab2fdb55af48b50e518265427378ee943abbe0ba337ca3d8485841cf507<br>a-deb/shots/c01-check-device-fresh.png sha256 5922f603248c6ebae1c4f004a46407bc2b7caa682e18459785bb9c03853f1eb1 |
| L-13 | minor | open | After the app quits, its open page shows contradictory banners: 'This page keeps trying and refreshes by itself when the app answers again' and 'this page cannot reconnect on its own' (as DMG MI-2) | a-deb-up/shots/c1-after-close.png sha256 90ab15257952bb33646db8067ccad51849c5ad0509d848ffeb0565cb56766149 |
| L-14 | minor | open | Launcher AI agents list prefixes every agent's grants with 'May read:', also for write and install grants ('May read: apps.use, apps.install, apps.records.write'); the grant names are exact and the browser Agents page describes each truthfully | a-deb-up/shots/wx2-agents-view.png sha256 4f01d9eac53e043423a12b41e12ea3d991c65ba3ad4c664176949ace9c4642ac |

New in this audit: L-13, L-14. L-14 is classed Minor rather than Major because the grant names shown are exact (`apps.records.write`, `apps.install`) and the browser Agents page, where such grants are given, describes each truthfully; only the launcher's verb understates them.

## 9. Harness defects

Not counted as findings.

| ID | What | Handling |
|---|---|---|
| H-1 | auditor's pkill -f pattern for a stand-in matched its own shell and ended the command | anchored the pattern; stand-in restarted; step rerun |
| H-2 | auditor pressed Authorize on a model error path before ticking a content kind (the button is correctly inert) | ticked 'the words you type to Sidekick'; rerun |
| H-3 | browser.py click_text found no visible control for the Sources 'Health' tab (role=tab button) | clicked the tab by its text with an XPath; rerun |
| H-4 | the 0.1.11 GA launcher could not open its file:// launch page in snap Firefox (a property of the old version, not of these bytes) | opened a copy of the launch page in the same browser to sign in to 0.1.11 for the upgrade state |

## 10. Not covered

- Interactive views: not exercisable on the desktop edition (section 6).
- Automated accessibility checking: the Linux harness has none; only a keyboard pass was done.
- Real hosted model providers and real accounts: stand-ins only, by the harness rules.
- Wayland and GNOME Shell sessions: the session is XFCE on Xvfb (X11).
- The key-file fallback with no Secret Service at all: the no-bus case still reached the Secret Service on the default path.
