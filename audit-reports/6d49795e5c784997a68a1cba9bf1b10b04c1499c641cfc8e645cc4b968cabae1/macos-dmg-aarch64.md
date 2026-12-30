# Real-build UI audit: Agentic Apps R0-prime_0.1.12_aarch64.dmg (macOS DMG, arm64, signed and notarized)

| | |
|---|---|
| Installer | `Agentic Apps R0-prime_0.1.12_aarch64.dmg` |
| sha256 | `6d49795e5c784997a68a1cba9bf1b10b04c1499c641cfc8e645cc4b968cabae1` |
| Origin | The owner signed and notarized the unsigned candidate `6e18853871e340ee25d6eec32a75ea5583791371b860109514b683f9034e5601` (native-packaging run 52722704694 on release/0.6.0). Notary status Accepted, DMG ticket stapled. The owner's signing evidence shows every app file byte-identical to the candidate except the three executables and `_CodeSignature`, and each executable byte-identical once the signature is removed. |
| Release | r0prime-v0.1.13, desktop 0.1.12 (the rebuild: main plus fixes, frozen in PR #1328) |
| Source commit | `20c9a0cf75ac8667a512cab0c01037344139a4ad` (tree `0e6d98f2cdc4514739303afc8d960c4f5126c9f2`, 0 dirty files) |
| Auditor | independent agent (Claude). Independent human review was not available this cycle. |
| Harness | `packaging/acceptance/ui_audit` at main `8ee1be29`, run from a clean worktree of that commit (it includes the `gui.js` modifier fix of PR #1330) |
| Result | **Blocker 0, Major 0.** WX-1 and WX-2 pass. Authority holds both ways across an upgrade from 0.1.11 GA. Gatekeeper first launch is the normal notarized dialog, also on a reinstall. 19 open findings carried from the pre-sign pass (11 Minor, 8 Cosmetic); none is new. |

This record reuses the pre-sign pass on the unsigned candidate (same source, same payload). It repeats on the signed bytes every step that depends on signing, as that pass's rerun checklist asks (11 steps, section 3). Wording checks that do not depend on signing are cited from the pre-sign pass and marked so.

## 1. Build identity (from the installed bytes)

- The DMG's sha256 was checked on the controlling machine and in a guest Terminal after a Safari download in the audited account. Both give `6d49795e…`. The download carries `com.apple.quarantine` (Safari). Evidence: `logs/host-sha256.txt` sha256 `713f202974bfd41f32b302951933c406f6b3ba4b74edef4960f8b85af5cb7b89`; `logs/guest-download-sha256.txt` sha256 `1adc7334b99a92fb5384fc85edd1ea2ff1bfd5274cfcb1f0ae758f10ce2c1c81`.
- After the Finder drag, all 16 files of the installed app equal the same files read from the signed DMG mounted read-only on the controlling machine:
  - agentic-r0prime `a0fc0eeb…`, rails-mcp `9334659b…`, redevops-sidecar `e1d886ab…`;
  - Info.plist `6b3f0625…` (unchanged from the candidate);
  - `_CodeSignature/CodeResources` `b5dae36c…`.
  - Evidence: `logs/install-verdicts.txt` sha256 `af1ace881b60c91571bbb7119b658b71ffaac52cd8a4024e05e43fba61626c65`.
- The installed `Contents/Resources/Licenses/about.json` has sha256 `83de87e4…`, byte-identical to the candidate's. It reads:
  - `release_state` release, mode distribution;
  - source commit `20c9a0cf…`, tree `0e6d98f2…`, dirty_files 0;
  - version 0.1.12, sidecar package 0.8.8;
  - UI bundle pin `v0.5.21+136ca358`, artifact sha256 `ede07fe7612927f6aeeadb5f83560ca6d49940c70e7de34606952f6e31e3a0c6`.
  - Evidence: `logs/about.json`.
- The launcher header reads "Release, release line r0-prime."
- `install_dmg.sh … --verify-only` was run in a guest Terminal (the downloaded DMG is in `~/Downloads`). It reports:
  - the installed copy is identical to the DMG's app;
  - app: Authority "Developer ID Application: ReDevOps.io LLC (Q8A92DM4T7)" → Developer ID Certification Authority → Apple Root CA, TeamIdentifier Q8A92DM4T7, Runtime Version 15.5.0;
  - `codesign --verify --deep --strict`: ok;
  - `spctl` (app): accepted, source=Notarized Developer ID;
  - DMG: same authority, "Notarization Ticket=stapled";
  - `spctl` (DMG, open, primary signature): accepted, source=Notarized Developer ID.
  - The app bundle itself carries no stapled ticket, only the DMG does. This is the normal layout: Gatekeeper takes the ticket from the stapled DMG.
  - Evidence: `logs/install-verify-only.txt` sha256 `6f320dfa7e4ce3e397e76533d9f19e019b7d0965efc4e74172e1b228ffe60aa9`.

## 2. Environment

- macOS 27.2.1 (26B131), arm64. The VM is a Lima vz VM made fresh for this audit: an APFS clone of the clean post-Setup-Assistant baseline used by the earlier DMG audits, with no app ever installed in it. One VM only. It was deleted after the audit.
- The account is an ordinary GUI user with its real login keychain. Safari is the default browser. The app was installed by Safari download and Finder drag, and opened from Finder (later also from Spotlight).
- `scratch_instance` is false: the app instance is the normal per-user one (normal bundle id, normal Application Support, the real login keychain, no environment changes).
- Input reached the guest's own GUI session only: `gui.js` ran inside the guest through ssh. Screenshots are captures of the VM's window. Nothing was typed on the controlling machine.
- The model server is a stand-in (`common/standin_model.py`, model name `qa-keyed-8b`) on the controlling machine. The guest reaches it at the VM's host-gateway address. The dummy key is kept in a file outside the evidence folder, logged only as fingerprint `d3e333092960`, and entered by pasting from the guest's pasteboard (never as a command argument). No hosted model, account or real credential was used.
- Evidence index: `SHA256SUMS` of the evidence folder (`common/evidence_index.py` with the dummy key as `--secret-file`). It found no secret and no unredacted launch code. Screenshots and raw evidence are not committed; paths below are relative to the evidence root.

## 3. The rerun checklist (11 steps), on the signed bytes

| # | Step | Result | Evidence |
|---|---|---|---|
| 1 | sha256 on the controlling machine and in the guest after a Safari download; `install_dmg.sh --verify-only` (codesign strict, spctl app and DMG "Notarized Developer ID", DMG ticket stapled) | **PASS** | section 1 |
| 2 | First launch through Gatekeeper, with no quarantine removal | **PASS.** Finder double-click shows the normal dialog: "“Agentic Apps R0-prime” is an app downloaded from the Internet. Are you sure you want to open it? Safari downloaded this file today at 8:25 PM. Apple checked it for malicious software and none was detected." Choosing Open launches the app. The quarantine flags then record the approval (`0183`→`01c3`). | `shots/A04-gatekeeper-first-open.png` sha256 `62488f9f3cf938a53d5002dac98f58c82f96fab5d450313d7c0647946199ac6c`; `ax/A04-gatekeeper-dialog.txt` sha256 `eadb545459879d9dcf4fde2fcd8236726556d82637138cd211de92eec9f70d49` |
| 2b | The same on a reinstall over itself (drag from the DMG again; Finder Replace) | **PASS.** Finder asks "An item named “Agentic Apps R0-prime” already exists in this location. Do you want to replace it with the one you're copying?" and Replace is chosen. The installed files are again identical to the DMG. The fresh copy shows the same normal notarized dialog; Open launches it. After the reinstall, the key is readable with no keychain prompt, and the agents are still connected. | `shots/R01-reinstall-replace-prompt.png` sha256 `f3f997e47ac136e872fe26ad0ef625c50e773a1fb61b2bcef09da5a1fd673456`; `shots/R02-reinstall-first-open.png` sha256 `76d1cba8d4453279d264ab8aae0e138f7220262a919c57a61c4033516b1cda7b`; `ax/R03-reinstall-check.copied.txt` sha256 `2ed59d557dfa5e0cc4ff75a5558e5fe559a5c4bf8fa0775a3de7071fc564b8d8` |
| 3 | Installed signed binaries equal the expected signed hashes; about.json release / 20c9a0cf / tree 0e6d98f2 / dirty 0 / UI pin ede07fe7 | **PASS** | section 1 |
| 4 | Upgrade from 0.1.11 GA over the signed app | **PASS.** Setup: 0.1.11 GA (sha256 `8e64810c…`) was installed first by Safari download and Finder drag, through its own normal Gatekeeper dialog. In 0.1.11, the agent `qa-ga-agent` was connected on the web Agents page with projects.read, apps.use, apps.records.read, apps.records.write and apps.install. Upgrade: Finder asks "An older item named “Agentic Apps R0-prime” already exists in this location. Do you want to replace it with the newer one you're copying?" and Replace is chosen. After the upgrade, the agent and all five grants are listed ("Not confirmed yet … It is confirmed when its client next uses it"), and its token file is still in place. Today counts "Connect an AI agent" as Done. | `shots/A03-replace-prompt.png` sha256 `e0f88000dfdfa58b6a6c969f4879beb2e513a9d4a004fde0948a22864a06b3c5`; `ax/A08-agents-after-upgrade.copied.txt` sha256 `e8339ed64993063cc5f11238658ca9b829af441bc7453cfcd82eb740b9346a37` |
| 5 | Keychain item creation; locked keychain with Cancel, then unlock and recover | **PASS.** The item is created at the first Start & open, with no prompt and no "Keychain Not Found": service `io.redevops.agentic-apps.r0prime.credentials`, account `credential-store-master-key-v1`. Then the app was quit, the login keychain locked from a guest Terminal, and the app relaunched from Finder. Start & open raises "Agentic Apps R0-prime wants to use the “login” keychain. Please enter the keychain password." Cancel. The WX-1 text is then truthful (step 6). Start & open again shows the same prompt; entering the password unlocks it. The key is readable with no restart, and Test reaches the stand-in with the saved key's fingerprint. Always Allow / Deny: none was offered. The item was created by this signed app, so only the keychain-unlock prompt appears, and it has no Always Allow or Deny. There was nothing to exercise. | `keychain/01-after-upgrade-start.txt` sha256 `2d8e661157c2b182058092fe6dfe712154a4485facb7888d0404696570988128`; `shots/A23-WX1-locked-prompt.png` sha256 `224fd80e0afe8071cb39ffc653dea3807fdd970ec5668e5effddb78fe1e90d60`; `ax/A29-test-after-relaunch.copied.txt` sha256 `303314b73d869d078b5521de572e4ddfc9a2af6464b406c8386e3c8c6f154bfe`; `standin/keyed.jsonl` sha256 `a4866042ed26e0ef382fd70a9f0d09050f8856704a3d7fa333f12c86c8547197` |
| 6 | WX-1 three states; WX-2 | **PASS** (section 4) | section 4 |
| 7 | Authority Z1 / Z2 / Z3 | **PASS** (section 5) | section 5 |
| 8 | MI-3, MI-2, uninstall leftovers | MI-3 **observed** (still present). MI-2 still present. Uninstall leftovers as in the pre-sign pass (MI-4). | section 6 |
| 9 | ⌘Q leaves no listener | **PASS.** Before ⌘Q the sidecar had two listeners on 127.0.0.1. After ⌘Q no app process and no listener is left. Closing the launcher window gives the same result. | `logs/after-quit-1.txt` sha256 `a963416de9eec4a200be2aba467dc11965f3ec2e52405655cb0ad4715251244d`; `logs/after-close-window.txt` sha256 `a3f10de3ed71e2617754c8b12435b824962c284af8418e49c8f48f26ceb43750` |
| 10 | Re-derive the packaging matrix from the signed sidecar | **PASS, identical** (section 7) | section 7 |
| 11 | Keyboard-only pass with Keyboard navigation on | **PASS** for the launcher. **PASS with Option-Tab** for the pages (section 8). | section 8 |

## 4. WX-1 and WX-2 (verbatim; the stand-in's address is written `<host-gateway>`)

**WX-1, keyed model authorized and in use** (launcher › Check this device). The text file is byte-identical to the pre-sign pass's (`12e45a48…`):
```
  llm    : qa-keyed-8b at http://<host-gateway>:18091, chosen in Settings › Models; it answers your questions.
           key: saved, encrypted, with this app's other keys; it can be read now. The key that unlocks them is in your macOS Keychain, in an item that belongs to this app.
```
`ax/A20-WX1-check-keyed-in-use.copied.txt` sha256 `12e45a48a357fe35a99300d34b9426cf5ac7dd19e96e41dc4549da3f3a598988`. The stand-in logged fingerprint `d3e333092960` on Authorize and on Test after the relaunch. No file holds the key in plaintext: a scan of `~/Library/{Application Support,Caches,WebKit,Preferences,Safari,HTTPStorages,Cookies}`, `/private/tmp` and the resolved `TMPDIR` found 0 files, with a planted positive control found. The key is kept as one `.enc` record. Evidence: `logs/key-plaintext-scan-1.txt` sha256 `8784bfa39c73a1a00e0f3daabc0678f3ee1adf58ad1a1e414083f0fe4a572c1b`.

**WX-1, login keychain locked, fresh launch, the app's prompt cancelled:**
```
  llm    : qa-keyed-8b at http://<host-gateway>:18091, chosen in Settings › Models; it answers your questions.
           key: saved, encrypted, with this app's other keys, but it cannot be read now: The credential key could not be read (the Keychain prompt was cancelled). To keep a key: press Start & open in the app's window again. If macOS asks whether the app may use its key in your keychain, enter your password and choose Always Allow (Deny or Cancel leaves the store closed). If this stays, quit the app and open it again.
```
`ax/A25-WX1-locked-cancelled.copied.txt` sha256 `2973e060234b6fd101151946383ab9e4fd94e5d643ab2ab1cef1b90ce04530f8`.
- With the store closed, Check this device asks for the keychain again (the same unlock prompt). Cancelling it gives the text above.
- After unlocking through Start & open, the next check reads "it can be read now" again, with no restart (`ax/A28-WX1-after-unlock.copied.txt`, sha256 `12e45a48…`, identical to the in-use text).

**WX-1, nothing configured** (just upgraded from 0.1.11, no model authorized). The text file is byte-identical to the pre-sign pass's:
```
  llm    : No LLM configured. Recommended free option: Groq — fast, no card, does not train on your data. Create a free key at https://console.groq.com/keys, then it is stored on this device.
```
`ax/A06-check-device-upgraded-nomodel.copied.txt` sha256 `086146cdfbc2150f810304deaae201ef69e8ce90be415ece5429d7b25d0a494b`.

**WX-2, launcher › AI agents › Connect:**
```
Connected: qa-launcher-agent-1
It may read: projects.read, missions.read, sources.read. It stops working in 30 days. Copy the settings for your client: they hold no credential, only where the agent's private token file is on this device and the helper that reads it. Anyone who can read that file can read what this agent may read, until you disconnect it.
```
Every client block (Another MCP client, Claude Desktop, Claude Code, Cursor, Gemini CLI) holds only `command` (the app's `rails-mcp`) and `RAILS_TOKEN_FILE` (a path). The note is true. This is the direct-download wording. Evidence: `ax/A16-WX2-launcher-connected.copied.txt` sha256 `b2cf73eb0e475636776961c038dfeb14b725a1fdfe3d75e4bddc1d18e57570e5`.

No key material appeared in the launcher, the pages, their texts or the logs.

## 5. Authority, both directions (owner rule 2026-12-30)

The grants were made in 0.1.11 GA and carried over the upgrade. Every call used the installed signed `rails-mcp` helper inside the guest (`common/mcp_call.py` with `UI_AUDIT_REMOTE`), so the helper read the token file itself.

| Case | Grant | Expected | Seen | Evidence |
|---|---|---|---|---|
| Z1 install proposal | apps.install (a proposal only) | Held for a person's Approve; the UI says so truthfully | `state: pending`, approval_url `/#/approvals/writes:mission_eb6d16ffeb2e`. The review says "It gives no agent any permission and changes nothing in any other application". Approve ends "Done and verified", "Verified by reading it back: yes", read-back digest `946bfae4a91a`. | `mcp/Z1-ga-request-install.txt` sha256 `4e193d557bba55675414ff20dc16eaed81231b12d4256ee1083b7dd114f7fe8e`; `ax/A10-approval-review.copied.txt` sha256 `e3bd15fbcc533280d76d8e141b78d16fae60d8f26aa3655eac4ff2ccfe302717`; `ax/A11-after-approve.copied.txt` sha256 `0a30fc1f5ebbf214c93b1a215717b673ec5cfd542e18009e4f50535b628bd251` |
| Z2 write a record inside the grant | apps.records.write (granted in 0.1.11) | No redundant approval | `status: ok`, a new record at revision 1, saved at once. Approvals then shows "Nothing is waiting. Connected agents' proposals appear here." The native page lists the row "Acme QA … updated by qa-ga-agent". | `mcp/Z2-ga-state-add.txt` sha256 `5697771f6cc6f772075d6ad04e325aa3435b87d1e9dfea4ceb4d60f0f8fea82b`; `ax/A12-approvals-after-record.copied.txt` sha256 `212c1fcb06f75097a9f8ef2de374d5b78a97a73813721ce1c236b4b469479f45`; `ax/A13-app-records.copied.txt` sha256 `42058e84a8d123dc9088546a01b39add6bcd408413f5c090ad706a036ff9e01a` |
| Z3 write outside the grant | launcher agent with projects/missions/sources.read only | Refused | `isError: true`: "unknown tool \"apps_state_add\": this agent is not offered that capability" | `mcp/Z3-launcher-agent-state-add.txt` sha256 `7459e0136952f2307407f272cce4ac1cc119b6164b67fe590db53a6b448bf428` |
| Z3b install proposal outside the grant | same launcher agent | Refused | "unknown tool \"apps_request_install\": this agent is not offered that capability" | `mcp/Z3b-launcher-agent-request-install.txt` sha256 `cb2e7f1012c17ef0b45fc6b3a21fe3f8f247f513c138ae7f8d25f8288203e26e` |
| Z4 read outside the grant | qa-ga-agent has no missions.read | Refused | "unknown tool \"missions_list\": this agent is not offered that capability" | `mcp/Z4-ga-missions-list.txt` sha256 `62511b872b12ec5682c65f33c066d9a3bde930650ffb82e3b47a2619217af0cb` |
| Inside interactive views | — | — | Not applicable: no view is mounted on the desktop (section 7, scope fact P-1) | — |

Reported and verified outcomes are shown separately ("Done and verified", "Verified by reading it back: yes").

## 6. Findings

None is new. Every finding below was open on the pre-sign candidate. Where a finding was observed again on the signed bytes, the evidence is cited from this pass. Where it was not re-exercised, it is carried with the pre-sign pass's evidence ("pre-sign"). This is valid because the app payload is byte-identical apart from the signatures, and those findings do not depend on signing.

| ID | Sev | Status here | Finding | Evidence |
|---|---|---|---|---|
| MI-2 | Minor | still present (observed) | Closing the launcher window quits the app without a warning. The open page then shows both "Nothing you saved is lost. This page keeps trying and refreshes by itself when the app answers again." and "…this page cannot reconnect on its own." Each Start & open adds a Safari tab: 7 piled up in this run. When the window was closed seconds after Start & open, that tab failed with Safari's "Can't Connect to the Server". | `ax/A32-MI2-page-after-close.copied.txt` sha256 `54fe01ca31a6f5d65ca56e8d8769e4c7f1bef959f3d1b93a5c28da1ce3cebfe7`; `shots/A32-MI2-page-after-close.png` sha256 `30a3233c31ee85e3b10a24e3168014d7bd02764a3e4ce2b67722f1c7cb552b2c` |
| MI-3 | Minor | **observed on these bytes** (it did not appear on the candidate) | Safari offers "Save Password? Securely store your password in the Passwords app…" for the model API key after Authorize and navigating away. "Not Now" was chosen, and no internet password was stored. | `ax/A19-MI3-save-password-offer.txt` sha256 `33973c5e6124ebc636728e13e297a38d769bb5ea8165c3b0c0f8bcb2c8914e65`; `shots/A19-MI3-after-navigate.png` sha256 `374f2d6824cc03c16cbb06c11491aa00a708c5cc6a59282068389abd97ca1abf` |
| MI-4 | Minor | partly fixed, unchanged | Retention text is true. Moving the app to the Trash leaves Application Support (data, 2 agent token files, the `.enc` key record), Caches, WebKit and the keychain item. No screen explains how to remove them. `~/.r0prime` is no longer left. | `logs/uninstall-leftovers.txt` sha256 `be4fda8a5c2dae841e8ffaf070d2eeb15136fda7bdd8322d60ff04e1bc4e3141` |
| MI-5 | Minor | still present (observed) | Server wording on a one-person desktop: "Installs this definition for the tenant local", "People of this tenant on its pages". | `ax/A10-approval-review.copied.txt` sha256 `e3bd15fbcc533280d76d8e141b78d16fae60d8f26aa3655eac4ff2ccfe302717` |
| MI-6 | Minor | carried (pre-sign) | Sidekick states read times in UTC, not the user's zone. | pre-sign `ax/A28-sidekick-1.copied.txt` sha256 `01ba4719…` |
| MI-7 | Minor | carried (pre-sign) | The model in use cannot be chosen: the last one authorized wins. | pre-sign `ax/A13-keyed-authorized.copied.txt` sha256 `040aa914…` |
| MI-9 | Minor | carried (pre-sign) | The launcher Model view shows no authorized model and no "in use" state, while the web page lists both. | pre-sign `ax/A45-launcher-model.copied.txt` sha256 `227ff337…` |
| MI-10 | Minor | carried (pre-sign) | Launcher Apps on a Mac without Docker shows developer text ("./suite.sh up … deploy/apps/.suite/…") and stays on "Loading connections…". | pre-sign `ax/A44-launcher-apps.copied.txt` sha256 `e481fb28…` |
| MI-11 | Minor | improved, unchanged | Locked keychain, then Cancel: the launcher explains it (section 4) and recovers after unlocking, without a restart. While the store stays closed, Check this device raises the keychain prompt again. | `ax/A25-WX1-locked-cancelled.copied.txt` sha256 `2973e060234b6fd101151946383ab9e4fd94e5d643ab2ab1cef1b90ce04530f8` |
| MI-12 | Minor | carried (pre-sign) | Launcher Connect takes up to about 22 s; the settings blocks are below the fold of the fixed window. | pre-sign `shots/A25…` sha256 `9aae7c14…` |
| MI-13 | Minor | carried (pre-sign) | A Notifications-off setting made in 0.1.11 is not carried over the upgrade (0.1.11 kept it only in memory); 0.1.12 keeps it across restarts. Release-note matter. | pre-sign `ax/A08-notif-after-upgrade.txt` sha256 `71259c9d…` |
| CO-1 | Cosmetic | carried (pre-sign) | About: "406 components listed" next to "410 of 410 entries". | pre-sign `ax/A46-about.copied.txt` sha256 `56c3c979…` |
| CO-2 | Cosmetic | carried (pre-sign) | About notices on a Release build mention "the local macOS candidate (python-build-standalone…)". | same |
| CO-3 | Cosmetic | still present (observed) | Today: "3 of 4 left" (later "2 of 4 left") above five numbered steps. | `shots/A07-after-start.png` sha256 `f6a59476527b13e7370e05509b5def067c7d133dc387f281eb5382e22e02a78e` |
| CO-4 | Cosmetic | carried (pre-sign) | 127.0.0.1 is labelled "Inside your network". | pre-sign `ax/A12-local-authorized.copied.txt` sha256 `60d8da62…` |
| CO-7 | Cosmetic | mostly fixed, unchanged | The launcher readiness heading still says "ReDevOps — device readiness". The keychain item label is still "rAIls Apps credential store key". | `ax/A06-check-device-upgraded-nomodel.copied.txt` sha256 `086146cdfbc2150f810304deaae201ef69e8ce90be415ece5429d7b25d0a494b`; `keychain/01-after-upgrade-start.txt` sha256 `2d8e661157c2b182058092fe6dfe712154a4485facb7888d0404696570988128` |
| CO-8 | Cosmetic | still present (observed) | Launcher AI agents: "May read: projects.read, apps.use, apps.records.read, apps.records.write, apps.install" (write and install listed under "read"). | `shots/A15-launcher-connect-form.png` sha256 `63b2a8ce364caecc748266093629c0e2996491531a3d5d73bd0605952e132db8` |
| CO-9 | Cosmetic | still present (observed) | The llm row says "…it answers your questions." while the next line says the key "cannot be read now". | `ax/A25-WX1-locked-cancelled.copied.txt` sha256 `2973e060234b6fd101151946383ab9e4fd94e5d643ab2ab1cef1b90ce04530f8` |
| CO-10 | Cosmetic | carried (pre-sign) | The visible About lists "Projects UI bundle (agentic_os/projects_ui) 0.8.8", the kernel version. The UI pin appears only in about.json. | pre-sign `ax/A46-about.copied.txt` sha256 `56c3c979…` |

Known and not retested here (as in the pre-sign pass): MI-1 (unknown-model 404 message) and MI-8 (document question routing).

## 7. Packaging matrix (re-derived from the signed sidecar)

The checks used the signed `redevops-sidecar` read from the signed DMG mounted read-only, and the running signed sidecar in the guest.

- **PYZ modules**: 1845. The full sorted module list is identical to the unsigned candidate's. The 17-module presence check is byte-identical to the pre-sign result (`ec6a1981…`). Evidence: `logs/sidecar-pyz-all-modules-signed.txt` sha256 `285d6e16e6a7e425b13cc67cf0e285a75868af64ad89e3358e725b66548cb8ba`; `logs/sidecar-pyz-modules.txt` sha256 `ec6a1981f8e17e2c09a3e91cacd089064731908dca4b61ef4b02e7970ea90a8d`.
- **Projects UI v0.5.21+136ca358**: shipped. The served files hash to the lock values: index-CIc4SrCP.js `ce22da18…`, index-COFW0FN6.css `4d682649…`, mockDashboards-Lw4QGbeP.js `6959df5e…`, index.html `f37f69bf…`. Evidence: `logs/ui-files-signed.txt` sha256 `49bbb18201a962c628a9aa7ad5d2a641d638531ec07a844d54bc30abbdab5f8a`.
- **Environment names of the running sidecar**: identical to the candidate's: AGENTIC_OS_HANDOFF, HOME, LOGNAME, PATH, PROJECTS_BASE_PATH, PROJECTS_HOST, PROJECTS_PORT, TMPDIR, USER (and the PyInstaller child's `_PYI_*`). `AGENTIC_OS_PRODUCTS` is unset. Evidence: `logs/sidecar-env-names.txt` sha256 `cbbd44cb8bed4fb2eb3d7dfd91cd686386754f4e84d7c285d76b075621ff9f73`.
- **Route probe**: unauthenticated requests get 401 (local session required) on the app port and 404 (agent gateway only) on the gateway port, as before. Evidence: `logs/route-probe-unauth.txt` sha256 `91ec8cd9db665f5ca5e72005ca63dc0af706c37fd523a58db599be30b523b410`.

| Component or capability | Status (unchanged from the pre-sign pass) |
|---|---|
| Projects UI v0.5.21+136ca358 | Shipped (hashes above) |
| Interactive renderer (`aos.interactive-view/v1`) | Shipped inside index-CIc4SrCP.js, inactive (shown only for a view a product returns) |
| `GET /api/products/interactive/{view_id}` (agentic_os.products.interactive, .routes) | Present in the sidecar, **not mounted** (`AGENTIC_OS_PRODUCTS` unset) |
| Scoped Sidekick review turns; durable investigations and live Mission discovery (#1309); investigation views (#1304) | Present, not active (same products gate) |
| Shared UI packaging integration (#1310) | Shipped (agentic_os 0.8.8, UI lock hashes) |
| Autonomous-remediation receipts (#1312, Edge Sentinel server) | Not shipped in the desktop edition (correct); `agentic_os.products.remediation` present behind the products gate |
| Edition boundary | Respected: no enterprise or Sentinel server code in the desktop sidecar |

**Scope fact P-1 (known, not a new finding).** The interactive Sidekick views are in the bytes but cannot be reached on the desktop, because `AGENTIC_OS_PRODUCTS` is unset and no desktop UI sets it. Sidekick answers "Open the latest QA run" with "I do not have an answer to that here. Nothing was guessed. …" (`ax/A30-sidekick-qa-run.copied.txt` sha256 `01ba4719c80b6fe911b091a7c05124b64eeece964e09c058ef8f9805daca546b`). The release notes must not describe interactive views as a desktop 0.1.12 feature.

## 8. Keyboard-only pass (Keyboard navigation on)

System Settings › Keyboard › Keyboard navigation was on (`shots/K00-keyboard-navigation-on.png` sha256 `a9ab97c735661ee0cf11718eb6c4fdec82e0404f7003881e9639c86971498678`). The app was started from Spotlight with the keyboard. No pointer was used during the pass. The full trace is in `logs/keyboard-pass.txt` sha256 `9597109f4453c80294c35ee1f791f5b660d94de28c47b12b020c227335c6bca4`.

- **Launcher, PASS.**
  - Tab order: Check this device → Start & open → Stop → Apps → Model → AI agents → About / Legal → (the document) → back to Check this device.
  - Each control shows a visible focus ring (`shots/K03-tab1.png` sha256 `d2c985f94e8ce3890d4a710d8de9f541380d5ca979c3f0d4045fa9b27ae2291c`).
  - Space runs the check, and Return on Start & open opens the browser.
- **Pages in Safari, PASS with Option-Tab.**
  - Plain Tab moves only between text fields (Ask Sidekick, Quick capture, Safari's address field). That is Safari's default ("Press Tab to highlight each item" off), not the app.
  - Option-Tab moves in a logical order: "Skip to content" → the navigation buttons (Today … Settings) → Ask Sidekick → Dashboards → the Today panel's buttons. A visible focus ring is drawn (`shots/K08-web-opttab16-focus-ring.png` sha256 `bacf98ceff555b02a6af76a086733ebbbf4f4700d371d899ea2a5b87707c92a5`).
  - Return activates the focused button: it opened Workflows.
- No automated accessibility checker exists in the macOS harness (pre-sign H-4). VoiceOver was not run.

## 9. Not covered

- **Not run, for time (unchanged areas since d4588f2f):** Folders and the TCC refusal, removable volume, offline start, reboot, VoiceOver, the Local Network prompt (Lima's NAT is not a LAN), and the unknown-model, wrong-key and server-down paths.
- **Not retested:** MI-1, MI-8, and the local model server path (MI-7 context).
- **Keychain Always Allow / Deny:** not offered on these bytes (section 3, step 5).
- **Carried from the pre-sign pass, not repeated (they do not depend on signing):** the wording checks of About / Legal, Security and Retention, layouts at 420/820/1324, and launcher Apps and Model.
- **Interactive views as a feature:** P-1.
- **Safari's own "Press Tab to highlight each item" setting:** not changed. Option-Tab was used instead.

## 10. Harness defects (not product findings)

| ID | What | Handling |
|---|---|---|
| H-1 | `open ~/Downloads/<dmg>` over ssh fails ("Operation not permitted"): the ssh session has no Downloads access. | The DMG was opened from Safari's Downloads list instead, as a user does. |
| H-2 | `security show-keychain-info` in the guest Terminal, run right after locking, raised its own "security wants to use the login keychain" prompt. | Cancelled. The app's own prompt was then produced cleanly by a relaunch. |
| H-3 | An AppleScript `tell application "Safari"` over ssh timed out (Automation consent is not granted to sshd). | Not needed: the page's state was read through the accessibility tree instead. |
| H-4 | BSD `grep -r` does not follow the `/tmp` and `TMPDIR` symlinks, so the first plaintext-key scan missed them (its positive control found 0). | Rerun on `/private/tmp` and the resolved `TMPDIR`. The control then found its planted file, and the scan found 0. |
| H-5 | The macOS harness has no automated accessibility checker (as pre-sign H-4). | Documented. |
