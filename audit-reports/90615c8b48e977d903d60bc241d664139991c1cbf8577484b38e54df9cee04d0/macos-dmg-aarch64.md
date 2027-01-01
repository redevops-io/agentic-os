# Real-build UI audit: Agentic Apps R0-prime_0.1.12_aarch64.dmg (macOS DMG, arm64, signed and notarized, build 29e29c73)

| | |
|---|---|
| Installer | `Agentic Apps R0-prime_0.1.12_aarch64.dmg` |
| sha256 | `90615c8b48e977d903d60bc241d664139991c1cbf8577484b38e54df9cee04d0` |
| Origin | The owner signed and notarized the unsigned candidate `8dfda407375ee1acdabd63a0b18d5e8f5ea838c1bff011b807508b1159891e4a` (the pre-sign UI audit of those bytes found Blocker 0, Major 0). DMG: "Developer ID Application: ReDevOps.io LLC (Q8A92DM4T7)", Notarization Ticket=stapled. The installed signed executables equal the owner's signing evidence (v3 EVIDENCE.txt lines 56–58); Info.plist and about.json are byte-identical to the candidate's. |
| Release | r0prime-v0.1.13, desktop 0.1.12 |
| Source commit | `29e29c73fc8e2941f107db9954f6d668b0a6640e` (tree `2734f86c5b9d4daf16ef39cc7ccb3f0c0145c5b8`, 0 dirty files) |
| Auditor | independent agent (Claude). Independent human review was not available this cycle. |
| Harness | `packaging/acceptance/ui_audit` at main `7bae3d7a`, run from a clean detached worktree of that commit. Auditor helper scripts were run alongside it (they are kept with the evidence). |
| Result | **Blocker 0, Major 0. No new product finding.** Gatekeeper first launch is the normal notarized dialog, also on a reinstall over itself. The upgrade from 0.1.11 GA keeps the agent and its grants. All six owner-ordered B8-01 states and the store-closed states pass, in order, on the signed bytes. WX-1 and WX-2 pass. Authority holds both ways. The packaging matrix re-derived from the signed sidecar is identical to the candidate's. The keyboard-only pass passes. 19 open findings are carried (11 Minor, 8 Cosmetic); all are known. |

This is the rerun checklist of the pre-sign pass on the unsigned candidate (`Rerun checklist for the SIGNED DMG`, 11 steps), executed completely on the signed bytes in a fresh VM. Nothing was reused from the pre-sign pass except as a comparison: every check in this report was made on the signed build.

## 1. Build identity (from the installed bytes)

- **DMG hash and signature.** sha256 `90615c8b…` on the controlling machine (`logs/host-dmg-sha256.txt` 0e137158) and in a guest Terminal after the Safari download, with quarantine `0083;…;Safari` (`logs/guest-download-sha256.txt` 47cb3861). `codesign -dvv` of the DMG: Authority "Developer ID Application: ReDevOps.io LLC (Q8A92DM4T7)" → Developer ID Certification Authority → Apple Root CA, TeamIdentifier Q8A92DM4T7, **Notarization Ticket=stapled**. `spctl -a -t open --context context:primary-signature`: accepted, source=Notarized Developer ID.
- **Installed app equals the DMG's app.** After the Finder drag, all 16 files of the installed app equal the DMG's app, both as mounted in the guest and as read from the signed DMG mounted read-only on the controlling machine (`logs/install-verdicts.txt` 9387724b):
  - agentic-r0prime `39cecf12…`, rails-mcp `c5702058…`, redevops-sidecar `14d5d500…`: equal to the owner's signing evidence;
  - Info.plist `6b3f0625…` and about.json `f2467d6b…`: unchanged from the candidate;
  - `_CodeSignature/CodeResources` `6d2c135e…`.
- **App signature.** Authority "Developer ID Application: ReDevOps.io LLC (Q8A92DM4T7)", TeamIdentifier Q8A92DM4T7, hardened runtime (flags 0x10000), Runtime Version 15.5.0. `codesign --verify --deep --strict`: valid on disk, satisfies its Designated Requirement (rc 0). `spctl -a -vv`: accepted, source=Notarized Developer ID.
- **about.json** (installed `Contents/Resources/Licenses/about.json`, `logs/about.json` f2467d6b): release_state **release**, mode distribution, commit `29e29c73…`, tree `2734f86c…`, dirty_files **0**, UI pin **v0.5.27+12d43f51**, artifact `b75d19f3…`, ui_bundle index-BFJulWVC.js `0097f5e7…`.
- **Visible identity.** The launcher header reads "Release, release line r0-prime." About / Legal: Version 0.1.12, release line r0-prime, Build Release, macos-arm64, launcher 0.1.12, source commit 29e29c73fc8e2941f107db9954f6d668b0a6640e, commit time 2026-12-31T15:12:32Z (`ax/M-about.copied.txt` 18060874, byte-identical to the pre-sign capture).

## 2. Environment

- macOS 27.2.1 (26B131), arm64. **One** Lima vz VM, made fresh for this audit as an APFS clone (`cp -c`) of the clean post-Setup-Assistant baseline `ui-audit-dmg-0c419c17/vm-baseline`, with the same clone recipe as the pre-sign pass. No app had ever been installed in it. The baseline's mtimes were identical before and after (`logs/baseline-mtimes-after.txt` e70df9a9). The VM was stopped and **deleted** at the end (`logs/limactl-delete.log` 04dc23b9).
- The account is an ordinary GUI user with autologin and its real login keychain. Safari is the default browser. Install was by Safari download and Finder drag; the app was opened from Finder (and later raised from Spotlight).
- `scratch_instance` is false: this is the normal per-user app instance (normal bundle id, normal Application Support, the real login keychain, no environment changes).
- Input reached only the guest's own GUI session: `gui.js` ran inside the guest through ssh. Screenshots are captures of the VM's window. Nothing was typed on the controlling machine. Keyboard navigation (`AppleKeyboardUIMode=2`) was set in the guest before Safari or the app was first started.
- Passwords: the guest's own login password was used **inside the guest only**, pasted from the guest's pasteboard, for the keychain unlock and wrong-password checks of step 5. No password was typed on the controlling machine.
- Model stand-ins (`common/standin_model.py`, sha256 `e4e04210…`), all on the controlling machine's loopback and reached from the guest at the VM's host gateway (written `<host-gateway>` here): keyed `qa-keyed-8b` :18191 with a dummy key (logged only as fingerprint **907790fdd884**; the key file stayed outside the evidence; it was entered by pasting from the guest pasteboard, never as a command argument), keyless `qa-onprem-13b` :18192, and local `qa-local-7b` (guest 127.0.0.1:11434 through an ssh reverse tunnel, the "Ollama" a user would run). No hosted model, account or real credential was used. Final request counts: keyed 24, keyless 18, local 27 (`standin/keyed.jsonl` 2faeec11).
- Credential-state tool: `b801/scratch-cred-tool/vmcred.sh` (sha256 `69bba502…`), run directly. Every call verified the target as the VM and returned rc 0. It was never used with kc-replace.
- Evidence: the dummy-key scan over the whole evidence folder found 0 files, with a positive control found (`logs/key-scan.txt` a696cb43). `common/evidence_index.py --secret-file <dummy key>` indexed the folder and found no secret. Home paths and the account name were scrubbed from the text captures. Screenshots and raw evidence are not committed; paths below are relative to the evidence root. Hash prefixes are given inline; the full sha256 of every cited file is in the evidence index at the end.

## 3. The rerun checklist (11 steps), on the signed bytes

| # | Step | Result | Evidence |
|---|---|---|---|
| 1 | sha256 on the controlling machine and in the guest after a Safari download; codesign strict; spctl for the DMG and the app ("Notarized Developer ID"); `Notarization Ticket=stapled` | **PASS** | section 1 |
| 2 | First launch through Gatekeeper, no quarantine removal | **PASS.** Finder double-click in /Applications shows the normal dialog: "“Agentic Apps R0-prime” is an app downloaded from the Internet. Are you sure you want to open it? Safari downloaded this file today at 1:14 PM. Apple checked it for malicious software and none was detected." (Cancel / Open). Open launches the app. | `shots/A09-gatekeeper-first-open.png` a90fbdda, `ax/A09-gatekeeper-dialog.txt` c69e5bb2 |
| 2b | The same on a reinstall over itself | **PASS.** After ⌘Q, a drag from the DMG: "An item named “Agentic Apps R0-prime” already exists in this location. Do you want to replace it with the one you're copying?" → Replace. The installed files equal the DMG again. The fresh copy shows the same notarized dialog (byte-identical text) → Open. Start & open with no keychain prompt; Check says the key "can be read now"; the web Test answers with the saved key's fingerprint. Notifications stay off. | `shots/R01-reinstall-replace-prompt.png` 6004a76d, `shots/R02-reinstall-first-open.png` 63d2f402, `ax/R02-reinstall-gatekeeper.txt` c69e5bb2, `ax/R03-reinstall-check.copied.txt` 6dafd5f4, `ax/R04-reinstall-test.txt` c8ba6f6c, `ax/R05-notif-after-relaunch.txt` 2143d67d |
| 3 | Installed binaries equal the expected signed hashes; about.json release / 29e29c73 / tree 2734f86c / dirty 0 / UI pin b75d19f3 / index-BFJulWVC.js 0097f5e7 | **PASS** | section 1 |
| 4 | Upgrade from 0.1.11 GA over the signed app | **PASS.** Setup: 0.1.11 GA (sha256 `8e64810c…`) was installed first by Safari download and Finder drag, through its own normal Gatekeeper dialog. In 0.1.11: Notifications set off; agent `qa-ga-agent` connected on the web Agents page with projects.read, apps.use, apps.records.read, apps.records.write and apps.install. Upgrade: "An older item named “Agentic Apps R0-prime” already exists in this location. Do you want to replace it with the newer one you're copying?" → Replace. Afterwards the agent and all five grants are listed ("Not confirmed yet … It is confirmed when its client next uses it"), its token file is still in place, and Today counts "Connect an AI agent" as Done. **MI-13 recorded again:** Notifications were on after the upgrade. | `shots/A08-upgrade-replace-prompt.png` 6014a50e, `ax/A13-agents-after-upgrade.copied.txt` 9d700379, `ax/A12-today-after-upgrade.copied.txt` 243e0c10, `ax/A14-notif-after-upgrade.txt` 197cfbad |
| 5 | Keychain item creation with no prompt; locked keychain + Cancel; recovery with no reload; Always Allow / Deny | **PASS.** See section 4. The item is created at the first Start & open with no prompt and no "Keychain Not Found" (service `io.redevops.agentic-apps.r0prime.credentials`, account `credential-store-master-key-v1`). Locked from a guest Terminal, a relaunch and Start & open raise "Agentic Apps R0-prime wants to use the “login” keychain. Please enter the keychain password." with **Cancel and OK only**; Cancel leaves a truthful closed store. Start & open again and the guest password: the already-open Settings tab, **with no reload**, shows "Selected" and "Key: saved"; Test answers with 907790fdd884; Check says "can be read now". A wrong password keeps the prompt open; Escape gives the closed-store text; a correct unlock then recovers. Always Allow / Deny: **not offered** (the item was made by this signed app, so only the unlock prompt appears). | `keychain/01-after-upgrade-start.txt` 903eb623, `shots/K5-prompt.png` d223ed91, `ax/K5-launcher-home.copied.txt` ffa73238, `ax/K5-models-closed.txt` 6eada23a, `shots/K6-unlock-prompt.png` 3ad44e90, `ax/K7-models-after-unlock-noreload.txt` 1ad96a25, `ax/K7-test-after-unlock.txt` b683fe8e, `ax/K8-WX1-after-unlock.copied.txt` 6dafd5f4, `shots/K9-wrong-password.png` 19df2b9a, `ax/K9-launcher-home.copied.txt` 8bfee07b |
| 6 | B8-01 in order S4 → IM → S3b → IM2 → recovery → F1, then control, S8 keep, FD-a, FD-c, W-C7 and the S8 remove box; 0 requests in each | **PASS, every state** (section 5) | section 5 |
| 7 | WX-1 (three states) and WX-2 | **PASS** (section 4) | section 4 |
| 8 | Authority Z1 / Z2 / Z3 / Z4 | **PASS** (section 6) | section 6 |
| 9 | MI-3, MI-2, WC-1, uninstall leftovers; ⌘Q leaves no listener | MI-3 **still present** (4 times). MI-2 **still present**. WC-1 **still present** (3 reproductions). Uninstall leftovers as before (MI-4). **⌘Q: PASS**: before ⌘Q the sidecar had two listeners on 127.0.0.1 (the app port and the agent-gateway port 47615); after ⌘Q no app process and no listener is left. ⌘W on the launcher gives the same (MI-2). | `logs/after-quit-1.txt` 81808ab6, `logs/after-close-window.txt` ff7c3e58, section 7 |
| 10 | Re-derive the packaging matrix (module list and env names) from the signed sidecar | **PASS, identical** (section 8) | section 8 |
| 11 | Keyboard-only pass with Keyboard navigation on (and a layout pass, if possible) | Keyboard: **PASS** for the launcher and the pages (section 9). Layout 820/420: not done (Not covered). | section 9 |

## 4. WX-1 and WX-2 (verbatim; the stand-in's address is written `<host-gateway>`)

**WX-1, nothing configured** (just upgraded from 0.1.11, no model authorized), `ax/A15-check-nomodel.copied.txt` 0f149c1d:
```
  llm    : No model is chosen yet: Sidekick answers only from this app's own help and your documents, without a model.
           → to add one, open Settings › Models (or the Model view in this window): the API key of a provider you choose, or the address of a model server on this computer or your network that speaks the OpenAI API.
```

**WX-1, keyed model selected and in use, store open**, `ax/S2-launcher-check.copied.txt` 6dafd5f4 (byte-identical to the pre-sign capture, and to the captures after the reinstall and after the in-session unlock):
```
  llm    : qa-keyed-8b at http://<host-gateway>:18191, selected in Settings › Models.
           key: saved, encrypted, with this app's other keys; it can be read now. The key that unlocks them is in your macOS Keychain, in an item that belongs to this app.
```

**WX-1, login keychain locked, fresh launch, the app's prompt cancelled**, `ax/K5-launcher-check.copied.txt` edb86642 (byte-identical to the pre-sign CTL capture and to this pass's CTL capture):
```
  llm    : qa-keyed-8b at http://<host-gateway>:18191, selected in Settings › Models, but it cannot answer now: its key cannot be read (the app's credential store is not open).
           key: saved, encrypted, with this app's other keys, but it cannot be read now: The credential key could not be read (the Keychain prompt was cancelled or denied). To read the saved key: press Start & open in the app's window again. If macOS asks for your keychain password, enter it and choose Always Allow (or OK, when that prompt offers only Cancel and OK); Deny or Cancel leaves the store closed. If this stays, quit the app and open it again. If it still stays, the app's keychain item may be missing or replaced, which unlocking does not fix: the app's window says which when you open its Model view.
```
The remedy's "(or OK, when that prompt offers only Cancel and OK)" matches the prompt these signed bytes raise. The launcher home at the same time: "Saved keys cannot be read now: The credential key could not be read (the Keychain prompt was cancelled or denied). Press “Start & open” again to read them once more (unlock the computer's keychain or answer the prompt if one asks); the running app then gets them, with no restart." That is what happened (step 5).

**WX-2, launcher › AI agents › Connect**, `ax/A22-WX2-launcher-connected.copied.txt` 5c8826a4:
```
Connected: qa-launcher-agent-1
It may read: projects.read, missions.read, sources.read. It stops working in 30 days. Copy the settings for your client: they hold no credential, only where the agent's private token file is on this device and the helper that reads it. Anyone who can read that file can read what this agent may read, until you disconnect it.
```
Every client block holds only `command` (the app's `rails-mcp`) and `RAILS_TOKEN_FILE` (a path). The note is true. Connect took 16 s (`logs/WX2-connect-timing.txt` 0f1b7a25, MI-12).

**No key in plaintext.** After the keyed authorization, a scan of `~/Library/{Application Support,Caches,WebKit,Preferences,HTTPStorages}`, `/private/tmp` and the resolved `TMPDIR` found 0 files holding the key, with a planted positive control found. `~/Library/Safari`, `~/Library/Containers/com.apple.Safari` and `~/Library/Cookies` are not readable over ssh (TCC), see H-7 (`logs/key-plaintext-scan-1.txt` a2dc2a2e). The key is kept as one `.enc` record. No key material appeared in the launcher, the pages, their captures or the logs.

## 5. B8-01 states, in the owner's order (signed bytes)

Terms as in the pre-sign pass: **READ** is the store-closed remedy ("To read the saved key: press Start & open… If it still stays, the app's keychain item may be missing or replaced, which unlocking does not fix…"); **STORE-R** is the same remedy beginning "To keep a key: …"; **MM** is the mismatch text; **CAUSE2** is the IM2 launcher cause.

Each state was set with the app quit, through vmcred. Then Start & open, the guest keychain-prompt detector, `vmcred check`, and captures of 14 surfaces: launcher home, Model view, launcher Test ×2 and Check; web Models, Your context, Summary and Today; web Test ×2; Sidekick ×3. **Comparison with the pre-sign pass:** of the 128 same-named captures of S4, IM, S3b, IM2, REC, F1, CTL, FD-a and W-C7, 122 have the same text as the pre-sign captures once window coordinates, ports and row ids are set aside. The other 6 (S4) differ only by the fourth kind of content (H-5). The launcher Check and Model texts are byte-identical where cited below.

| # | State (vmcred file) | Verdict | Words seen (verbatim, abbreviated) | Keyed requests | Evidence |
|---|---|---|---|---|---|
| 1 | **S4**: rm-enc me_31da3e0fd9, store open (`vmcred/01-S4-rm-enc.txt`) | **PASS** | <ul><li>Web: "…is selected, but its key is missing. Enter the key again in Settings › Models." · **Selected · key missing** · "Key: missing. Type it again under API key below, then Authorize this address again."</li><li>Test: "Did not answer / The key kept for this address is missing…". Sidekick: "The key kept for the model is missing, so nothing was sent to it…" (WC-2 wording).</li><li>Launcher Model row: "…Save this address again". Check: "its key is missing".</li><li>**S4R**: the key entered again gave new row me_6e38852fdc, which answered.</li></ul> | 12→12 (S4R 12→14, fingerprint 907790fdd884) | `ax/S4-models.vis.txt` 83b6d8bc, `ax/S4-launcher-model.copied.txt` 791b9d2c, `ax/S4-sidekick-1.vis.txt` 495dd57c, `ax/S4R-key-again.copied.txt` bbd94110 |
| 2 | **IM**: kc-delete, `.enc` present (`vmcred/02-IM-kc-delete.txt`) | **PASS** | <ul><li>Web: READ · "Key: saved, but it cannot be read now. It is not removed…".</li><li>Launcher home, Model view and Check give the cause: "Saved keys exist in ~/Library/Application Support/io.redevops.agentic-apps/credentials, but the key that opens them is missing from the computer's keychain, so no new key was made (it could not open them). Nothing was changed…".</li><li>**No** new keychain item was made (`vmcred/IM-after-start-check.txt`). No prompt.</li></ul> | 14→14 | `ax/IM-models.vis.txt` 2a545351, `ax/IM-launcher-home.copied.txt` 0b919480, `ax/IM-launcher-check.copied.txt` 02d7c846 |
| 3 | **S3b**: step A folder-aside, start (new item cdat 20270101102829Z, new key-check; launcher home only "Running at…", true for an empty store); step B folder-swap-back, start (`vmcred/03`, `04`) | **PASS** | <ul><li>**MM on all 14 captures**: "The keys saved in this app were locked with a different key than the one the computer's keychain gave the app now, so they cannot be opened. Nothing was changed. If the keychain item was replaced or removed, restore it and start the app again."</li><li>Launcher home: "Saved keys cannot be read now: MM". No unlock / keychain-password / Always Allow advice. No prompt.</li></ul> | 14→14 | `ax/S3b-models.vis.txt` cca28907, `ax/S3b-launcher-home.copied.txt` 1c9de39d |
| 4 | **IM2 = FD-b**: kc-delete + rm-enc me_6e38852fdc (`vmcred/05-IM2-kc-delete-rm-enc.txt`) | **PASS** | <ul><li>Launcher home and Check give **CAUSE2**: "…was set up with a key that is missing from the computer's keychain, so no new key was made. Nothing was changed. That folder holds no saved keys, so nothing is lost by starting it again…".</li><li>Web: **Selected · key missing** · "Key: missing. It can be typed again under API key once the app's credential store is open, then Authorize this address again."</li><li>fdscan: no "Key: saved", "not removed", "used without being entered again" or "saved key kept". The only "cannot be read now" is the generic store note (O-2, known); STORE-R follows the missing sentence (O-1, known).</li></ul> | 14→14 | `ax/IM2-models.vis.txt` a5ffd81b, `ax/IM2-launcher-home.copied.txt` 654d653c, `ax/IM2-launcher-check.copied.txt` ec1228e0, `logs/fdscan-IM2.txt` 7e17a3ce |
| 5 | **Recovery (REC)**: folder-aside, as the launcher asked (`vmcred/06-REC-folder-aside.txt`) | **PASS** | <ul><li>New item (cdat 20270101105334Z). Every surface: "…its key is missing. Enter the key again in Settings › Models."</li><li>**REC2**, key entered again: "Authorized http://&lt;host-gateway&gt;:18191… Test: The model answered." "Key: saved." New row me_772088cfb7 with `.enc`.</li></ul> | 14→14; REC2 14→16 (907790fdd884) | `ax/REC-models.vis.txt` fa0e554e, `ax/REC2-key-again.copied.txt` bbd94110 |
| 6 | **F1**: row me_772088cfb7 set to key_env QA_UNSET_KEY, key_stored false (`logs/F1-edit.txt` 8465111d, restored afterwards) | **PASS** | <ul><li>Every surface: "…is selected, but its key is missing: the variable QA_UNSET_KEY is not set for this app. An app opened from Finder, the Dock or the App Store does not receive variables set in a shell, so a key cannot be named that way here."</li><li>Web Test: "Did not answer / No key was sent: the variable QA_UNSET_KEY is not set for this app. … then save this address again." (F1, known.) Check: "key: read from the variable QA_UNSET_KEY, which is not set for this app."</li></ul> | 16→16 | `ax/F1-models.vis.txt` 5b7bda43, `ax/F1-test-http___<host-gateway>_18191_.vis.txt` 53fc274f, `ax/F1-launcher-check.copied.txt` 493f556b |

**Prompt detector:** at the Start & open of every open-store stage (S4, IM, S3b A/B, IM2, REC, F1, REC3) there was **no** guest keychain prompt.

### Store-closed states (login keychain locked from a guest Terminal; the app's prompt Cancelled in the guest)

| State | Verdict | Words seen | Keyed requests | Evidence |
|---|---|---|---|---|
| **Control S3a** (keyed row, `.enc` present) | **PASS** | <ul><li>"…is selected, but it cannot answer now: its key cannot be read (the app's credential store is not open). READ" · **Selected · cannot answer now** · "Key: saved, but it cannot be read now. It is not removed: once the app's credential store opens again, it is used without being entered again."</li><li>Launcher home: "Saved keys cannot be read now: … Press “Start & open” again…". The Model view banner ends "…a key saved earlier is kept." Check: the WX-1 locked form (section 4). **CO-9 stays fixed.** The keychain item was unchanged (cdat 20270101105334Z).</li></ul> | 16→16 | `ax/CTL-models.vis.txt` 2a545351, `ax/CTL-launcher-check.copied.txt` edb86642, `ax/CTL-launcher-home.copied.txt` d5486078 |
| **S8 keep** (blank re-authorize, `.enc` present) | **PASS** | <ul><li>"Not saved: the test failed. The model was not asked: The key kept for this address cannot be read now: … The saved key stays with this address either way. Check the address, the model name and the key, or choose Save anyway."</li><li>Save anyway: "Authorized http://&lt;host-gateway&gt;:18191. Only the kinds you ticked may be sent there. **Its saved key was kept.** The address was kept although its test did not pass…".</li><li>Row me_772088cfb7 key_stored true; `.enc` `f574be3c…` unchanged (`api/S8K-state.txt`). True.</li></ul> | 16→16 | `ax/S8K-result.txt` cee406b0, `ax/S8K-saveanyway.txt` d165a01b |
| **FD-a** (rm-enc me_772088cfb7, store closed; `vmcred/07-FDa-rm-enc.txt`) | **PASS** (N-FD1 stays fixed) | <ul><li>All 14 surfaces: "…is selected, but its key is missing. It can be entered again in Settings › Models once the app's credential store is open; it is not open now. STORE-R" · **Selected · key missing** · "Key: missing. It can be typed again under API key once the app's credential store is open, then Authorize this address again."</li><li>Summary and Check: "…its key is missing, and the app's credential store is not open, so it cannot be entered again yet."</li><li>Launcher home: "The app's credential store is not open: The credential key could not be read (…)." No "a key saved earlier is kept", no "Key: saved", no "not removed".</li></ul> | 16→16 | `ax/FDA-models.vis.txt` a5ffd81b, `ax/FDA-launcher-model.copied.txt` 62ee98c6, `ax/FDA-launcher-check.copied.txt` baf0d26f, `logs/fdscan-FDA.txt` 5ab1e315 |
| **FD-c** (FD-a, blank re-authorize, Save anyway) | **PASS** | <ul><li>"Not saved: the test failed. The model was not asked: The key kept for this address is missing. … STORE-R Check the address, the model name and the key, or choose Save anyway."</li><li>Save anyway: "Authorized … The address was kept although its test did not pass: … missing …". **"Its saved key was kept" is absent** (0 hits).</li><li>New row me_04be4bc883 key_stored false. Web "Your questions go to …", with no Key line. Launcher "No key." Check "key: none is kept or named for it."</li></ul> | 16→16 | `ax/FDC-1.txt` 1bbc8ed2, `ax/FDC-2.txt` de87eca2, `ax/FDC-launcher-model.copied.txt` 5a504d2a, `ax/FDC-launcher-check.copied.txt` 16c9cbef |
| **W-C7** (authorize keyless qa-onprem-13b while closed) | **PASS** | <ul><li>"Authorized http://&lt;host-gateway&gt;:18192. Only the kinds you ticked may be sent there. Test: The model answered."</li><li>Web: "Your questions go to http://&lt;host-gateway&gt;:18192 (qa-onprem-13b)." · Selected · no Key line. Test "Answered". Summary "qa-onprem-13b Selected". Today 2 of 4 left.</li><li>Check: "qa-onprem-13b … selected in Settings › Models. key: none is kept or named for it." Banner: "…A new key cannot be saved until this is solved." (N-R3 holds). N-FD2 hint present (known). Sidekick was answered by the keyless stand-in.</li></ul> | keyless 0→10. Keyed 16→18: the two Tests a person pressed on the FD-c keyless 18191 row, 401 with no auth header. Launcher Test: "The server asks for a key (HTTP 401). This app cannot keep a key right now, so a server that needs one cannot be used yet." True. | `ax/WC7-authorize.txt` af59708f, `ax/WC7-models.vis.txt` 77db94cd, `ax/WC7-launcher-check.copied.txt` 86827fb0, `ax/WC7-launcher-model.copied.txt` b16e8c4f |
| **Recovery from the closed store (REC3)**: VM restart, so autologin unlocked the login keychain; no password typed | **PASS** | <ul><li>Start & open with **no prompt**. The same item (cdat 20270101105334Z). The store is open ("Keys you enter are kept encrypted on this computer. The key that unlocks them is in your macOS Keychain.").</li><li>**All settings survived an OS restart:** qa-onprem-13b Selected, the keyless 18191 row, the local row, Notifications off (`ax/M-notif-ax.txt`).</li><li>Key entered again: "Authorized … Test: The model answered." "Key: saved." New row me_ff433b9855 with `.enc`.</li></ul> | 18→20 (two Tests a person pressed on the keyless row, 401, no auth), then 20→22 with 907790fdd884 | `ax/REC3-models.vis.txt` d66ed238, `ax/REC3-launcher-check.copied.txt` 86827fb0, `ax/REC3-key-again.txt` c97778d8 |
| **S8 remove box** (store open, server 401) | **PASS** | <ul><li>"Remove the key saved for this address and model. Unticked, a blank key field keeps it." ticked, key field blank: "Not saved: the test failed. The address did not answer like a model server: The server asks for a key (HTTP 401). Enter its key in the API key field, then try again…".</li><li>Save anyway: "Authorized … **Its saved key was removed.** The address was kept although its test did not pass…".</li><li>The `.enc` was deleted; only key-check is left (`api/S8r-state.txt`). Security then says "0 kept" (true).</li></ul> | 22→24: GET /v1/models and POST, both 401 with no auth header | `ax/S8r-1.txt` 8a2015d1, `ax/S8r-2.txt` 2239748b |

**Requests without a key.** Every keyless or missing-key state sent **0** requests to the keyed stand-in. The only keyed requests without an auth header are the Tests a person pressed on a row that has no key, and the S8 remove-box test: 6 in all, each answered 401. Every keyed request that carried a key carried fingerprint 907790fdd884 (`standin/keyed.jsonl` 2faeec11).

## 6. Authority, both directions (owner rule 2026-12-30)

The grants were made in 0.1.11 GA and carried over the upgrade. Every call used the installed signed `rails-mcp` inside the guest (`common/mcp_call.py` with `UI_AUDIT_REMOTE`), so the helper read the agent's token file itself.

| Case | Grant | Expected | Seen | Evidence |
|---|---|---|---|---|
| Z1 install proposal | apps.install (a proposal only) | Held for a person's Approve; the UI says so truthfully | `state: pending`, request mission_bc75bb1f3292. The review shows the MI-5 wording. Approve ends "Done and verified", "Verified by reading it back: yes", read-back digest 946bfae4a91a. | `mcp/Z1-ga-request-install.txt` 9455a069, `ax/A23-approval-review.copied.txt` 18f2f124, `ax/A24-after-approve.copied.txt` 0a30fc1f |
| Z2 write a record inside the grant | apps.records.write (granted in 0.1.11) | No redundant approval | `status: ok`, rec_d7e7895de68f93ee8f34 at revision 1, saved at once. Approvals: "Nothing is waiting. Connected agents' proposals appear here." The native page lists the row "Acme QA … updated by qa-ga-agent". | `mcp/Z2-ga-state-add.txt` bef1da78, `ax/A25-approvals-after-record.copied.txt` 212c1fcb, `ax/A27-app-records.copied.txt` 2f5f909c |
| Z3 write outside the grant | launcher agent with projects/missions/sources.read only | Refused | `isError`: "unknown tool \"apps_state_add\": this agent is not offered that capability" | `mcp/Z3-launcher-agent-state-add.txt` 7459e013 |
| Z3b install proposal outside the grant | same launcher agent | Refused | "unknown tool \"apps_request_install\": this agent is not offered that capability" | `mcp/Z3b-launcher-agent-request-install.txt` cb2e7f10 |
| Z4 read outside the grant | qa-ga-agent has no missions.read | Refused | "unknown tool \"missions_list\": this agent is not offered that capability" | `mcp/Z4-ga-missions-list.txt` 62511b87 |
| Inside interactive views | — | — | Not applicable: no view is mounted on the desktop (scope fact P-1, section 8) | — |

The tools `rails-mcp` lists match each agent's grant (`mcp/ga-agent-tools.txt` be556e1a, `mcp/launcher-agent-tools.txt` bae9278a). Reported and verified outcomes are shown separately ("Done and verified", "Verified by reading it back: yes").

## 7. Findings

**No new product finding.** Every finding below was open, and known, before this pass. Each was observed again on the signed bytes; the evidence is from this pass. Classes are unchanged. Items the owner ruled on are marked "accepted".

| ID | Sev | Status here | Finding | Evidence |
|---|---|---|---|---|
| WC-1 | Minor | KNOWN (accepted), **still present** | The launcher home keeps the last "Check this device" output, with no time on it, after the model state changes. Reproduced 3 times: after W-C7 selected qa-onprem-13b the home still named qa-keyed-8b (byte-identical to the FD-c Check); after REC3 and the S8 remove box made qa-keyed-8b Selected it still named qa-onprem-13b, until a new Check. | `ax/WC7-launcher-home.copied.txt` 16c9cbef, `shots/K03-launcher-tab3.png` 7f1e9ac9 |
| MI-2 | Minor | KNOWN, still present | ⌘W on the launcher window quits the app without a warning (0 processes, 0 listeners afterwards). The open page then shows both "Nothing you saved is lost. This page keeps trying and refreshes by itself when the app answers again." and "…this page cannot reconnect on its own." Each Start & open adds a Safari tab (about a dozen by the end). | `ax/MI2-page-after-close.txt` 18476c92, `logs/after-close-window.txt` ff7c3e58 |
| MI-3 | Minor | KNOWN, still present | Safari offers "Save Password? Securely store your password in the Passwords app…" for the model key on the navigation after an Authorize with a key: 4 times (after the first keyed authorization, S4R, REC2 and REC3). Not Now each time; no internet password was stored. | `shots/A20-MI3-after-navigate.png` ba9a0e58, `ax/A20-MI3.txt` 07ec7457, `ax/REC3-MI3-save-password.txt` caf6ea01 |
| MI-4 | Minor | KNOWN, partly fixed (unchanged) | Retention is true. Moving the app to the Trash leaves Application Support (authority, context, credentials, 2 agent token files), Caches, WebKit and the keychain item, with no removal guidance. No `~/.r0prime`. (`credentials.aside-*` are vmcred artefacts.) | `logs/uninstall-leftovers.txt` e896af28, `ax/M-retention.copied.txt` 27f159c9 |
| MI-5 | Minor | KNOWN, still present | Approval review: "Installs this definition for the tenant local", "People of this tenant on its pages". | `ax/A23-approval-review.copied.txt` 18f2f124 |
| MI-7 | Minor | KNOWN, still present | The last authorized model becomes Selected; there is no way to choose. Wording "Selected" / "Allowed, not selected". | `ax/A19-keyed-authorized.copied.txt` aa36ef46 |
| MI-9 | Minor | KNOWN, improved (unchanged) | The launcher Model view lists every row with Selected / Allowed, not selected and the key state; its form ("Use it for", Save) still differs from the web form. | `ax/S2-launcher-model.copied.txt` 5b5efb96 |
| MI-10 | Minor | KNOWN, still present | Launcher Apps without Docker: "…the folder that ./suite.sh up printed, by default deploy/apps/.suite/&lt;compose project&gt;/ in the suite's folder". | `ax/M-launcher-apps.copied.txt` e3ae6280 |
| MI-11 | Minor | KNOWN, improved (unchanged) | Locked keychain + Cancel is explained truthfully and recovers after an unlock with no restart and no reload (step 5). While the store stays closed, the Model view, Check and Test raise the keychain prompt again. | `ax/K5-launcher-check.copied.txt` edb86642, `ax/K7-models-after-unlock-noreload.txt` 1ad96a25 |
| MI-12 | Minor | KNOWN | Launcher Connect took 16 s; the settings blocks are below the fold. | `logs/WX2-connect-timing.txt` 0f1b7a25 |
| MI-13 | Minor | KNOWN (accepted), still present | Notifications set off in 0.1.11 were on after the upgrade. Set off in 0.1.12, the setting survived ⌘Q, a reinstall over itself and an OS restart. Release-note matter. | `ax/A14-notif-after-upgrade.txt` 197cfbad, `ax/R05-notif-after-relaunch.txt` 2143d67d, `ax/M-notif-ax.txt` 5358370d |
| WC-2 | Cosmetic | KNOWN (accepted), still present | Sidekick says "Test it there, then ask again." in S4, FD-a, IM2 and REC. | `ax/FDA-sidekick-1.vis.txt` 97315bb6 |
| CO-1 | Cosmetic | KNOWN, still present | About: "406 components listed" next to "410 of 410 entries". | `ax/M-about.copied.txt` 18060874 |
| CO-2 | Cosmetic | KNOWN, still present | About: "…the local macOS candidate (python-build-standalone CPython 3.12.10)" on a Release build. | `ax/M-about.copied.txt` 18060874 |
| CO-3 | Cosmetic | KNOWN, still present | Today: "3 of 4 left" (later "2 of 4 left") above five numbered steps. | `ax/A12-today-after-upgrade.copied.txt` 243e0c10 |
| CO-4 | Cosmetic | KNOWN, still present | 127.0.0.1 is labelled "Inside your network". | `ax/A18-local-authorized.copied.txt` 6fcf2024 |
| CO-7 | Cosmetic | KNOWN, mostly fixed (unchanged) | The readiness heading is still "ReDevOps — device readiness". (The keychain item's label was not re-read in this pass.) | `ax/A15-check-nomodel.copied.txt` 0f149c1d |
| CO-8 | Cosmetic | KNOWN, still present | Launcher AI agents: "May read: projects.read, apps.use, apps.records.read, apps.records.write, apps.install" (write and install listed under "read"). | `ax/A21-launcher-agents.copied.txt` 4d6f903b |
| CO-10 | Cosmetic | KNOWN (accepted), still present | About lists "Projects UI bundle (agentic_os/projects_ui) 0.8.8" (the kernel version). The pin v0.5.27+12d43f51 is only in about.json. | `ax/M-about.copied.txt` 18060874 |

**Known and accepted, with no class (as in the pre-sign pass), still present:** O-1 (IM2's web remedy STORE-R follows the missing sentence; the launcher gives CAUSE2), O-2 (the conditional store note "…any key saved earlier cannot be read now (it stays saved)" in FD-a, FD-c, IM2 and W-C7), N-FD2 (launcher hint "Leave it empty to keep the key already saved for this address and model." where no key is saved), F1 (web Test "…then save this address again."). **Fixed and still fixed:** WX-1, WX-2, CO-9, N-FD1, N-R3.

**Known items of other platforms' passes** (L-16, A-1, C-BB1, C-P1, C-P2, F-L1, WF-1): not exercised by this macOS checklist.

**Not retested here:** MI-1 (unknown-model message), MI-6 (times in UTC), MI-8 (document question routing).

**Observations, not findings:**
- The Keychain unlock prompt of these signed bytes offers only Cancel and OK. The app's remedy text already names that case.
- Plain Tab in Safari reaches every control on the pages in this VM (Keyboard navigation on). Links such as "Skip to content" need Option-Tab, as is Safari's default.

## 8. Packaging matrix (re-derived from the signed sidecar)

The checks used the signed `redevops-sidecar` read from the signed DMG mounted read-only on the controlling machine, and the running signed sidecar in the guest.

- **PYZ modules**: 1845. The full sorted module list is identical to the unsigned candidate's (`logs/sidecar-pyz-all-modules-signed.txt` 285d6e16, `285d6e16…` for both). The 17-module presence check is byte-identical to the pre-sign result (`logs/sidecar-pyz-modules.txt` ec6a1981).
- **Projects UI v0.5.27+12d43f51**: shipped. The sidecar holds the same 4 UI files (`logs/sidecar-ui-files.txt` 5b3a291d). Served: index-BFJulWVC.js `0097f5e7…` (equals the lock), index-COFW0FN6.css `4d682649…`, mockDashboards-Lw4QGbeP.js `6959df5e…`, all 200 (`logs/ui-asset.txt` 507bfd8c).
- **Environment names of the running sidecar** (names only): AGENTIC_OS_HANDOFF, HOME, LOGNAME, PATH, PROJECTS_BASE_PATH, PROJECTS_HOST, PROJECTS_PORT, TMPDIR, USER (and the PyInstaller child's `_PYI_*`). **`AGENTIC_OS_PRODUCTS` is unset** (`logs/sidecar-env-names.txt` 7a3608b5).
- **Route probe**: unauthenticated requests get 401 auth_required on the app port and 404 "this port serves the agent gateway only" on port 47615 (`logs/route-probe-unauth.txt` 0672e7b1).

| Component or capability | Status (identical to the pre-sign pass) |
|---|---|
| Projects UI v0.5.27+12d43f51 | Shipped (hashes above; about.json pin artifact `b75d19f3…`) |
| Interactive renderer (`aos.interactive-view/v1` ×2, `/api/products/interactive/` ×1, `askSidekick` ×4 in the served bundle) | Shipped in the bundle, **inactive** (`logs/ui-interactive-strings.txt` 3c8312ba) |
| products.*, mission.api, security_timeline, operator_sdk, products.remediation, mission.sentinel | Present in the pyz, **not mounted** (`AGENTIC_OS_PRODUCTS` unset) |
| Edge Sentinel / corrective modules | Not in the desktop build (correct: server product). Edition boundary respected. |

**Scope fact P-1 (known, not a finding).** The interactive Sidekick views are in the bytes but cannot be reached on the desktop, because `AGENTIC_OS_PRODUCTS` is unset and no desktop UI sets it. The release notes must not describe interactive views as a desktop 0.1.12 feature.

## 9. Keyboard-only pass (Keyboard navigation on)

System Settings › Keyboard › Keyboard navigation was on (`shots/K00-keyboard-navigation-on.png` 6cb96a28, `ax/K00-keyboard-settings.txt` 98b1dc1e: "Keyboard navigation = 1"). `AppleKeyboardUIMode=2` was written in the guest before Safari or the app first started (the pre-sign pass's H-7 remedy). No pointer was used during the pass: the launcher was raised with Spotlight (⌘Space, its name, Return), Safari with ⌘Tab, pages opened with ⌘L. Full trace with the focused element after each key: `logs/keyboard-pass.txt` 7ad2a105.

- **Launcher: PASS.**
  - Tab order: Check this device → Start & open → Stop → "Didn't see the app? Show its address" → Apps → Model → AI agents → About / Legal → (the document) → back to Check this device. Shift-Tab reverses it.
  - A visible focus ring is drawn (`shots/K03-launcher-tab3.png` 7f1e9ac9, on About / Legal).
  - Space on Check this device ran the check (`ax/K04-launcher-space-check.copied.txt` 16c9cbef). Return on Model opened the Model view; Return on "← Back" returned.
- **Pages in Safari: PASS.**
  - Plain Tab moves in a logical order: the navigation buttons (Today … Connections, Settings) → Ask Sidekick → Dashboards → the Today panel's buttons (Look again, Hide, Connections › Apps …).
  - A visible focus ring is drawn (`shots/K08-web-tab14-focus-ring.png` 430e2b32). Return on the focused "Connections › Apps" opened that page.
  - Option-Tab also reaches links; the first stop is "Skip to content".
- No automated accessibility checker exists in the macOS harness. VoiceOver was not run.

## 10. Not covered

- **Layouts at 820 and 420:** the Safari window cannot be resized from the harness (AppleScript to Safari over ssh times out, H-2).
- **Keychain Always Allow / Deny:** not offered on these bytes (step 5).
- **F5c / S5b consent and https-blocked rows**, and therefore N-R1, N-R2, L-R1 and F-L1: optional, not run.
- **MI-1, MI-6, MI-8**; VoiceOver; an automated accessibility check; the Local Network prompt (Lima's NAT is not a LAN); offline start; removable volume; Folders and the TCC refusal; the wrong-key and server-down paths.
- **Sidekick interactive prompts:** not asked. Inactivity is shown by the environment names and the module list (P-1).
- **The keychain item's label** (the other half of CO-7) was not re-read.
- **Plaintext-key scan of Safari's protected folders** (`~/Library/Safari`, `Containers/com.apple.Safari`, `Cookies`): not readable over ssh (H-7).
- **The independent check from another account** (`verify_dmg.sh --expect signed`) and the os-store checks belong to the installer-evidence work, not to this UI audit.

## 11. Harness defects (not product findings)

| ID | What | Handling |
|---|---|---|
| H-1 | ssh inside a heredoc swallowed the script's stdin, and zsh does not word-split a command held in a variable, so some calls silently did not run (as pre-sign H-1). | Every ssh and helper call gets `</dev/null`; helpers run under bash; the affected calls were rerun. |
| H-2 | AppleScript to Finder ("close every window") and to Safari over ssh timed out: Automation consent is not granted to sshd. | Not needed: state was read through the accessibility tree, and Finder was driven with `gui.js`. |
| H-3 | Input was lost when focus moved: the first click on the signed DMG link after Calendar quit, and the first `open -a Terminal`. | Repeated once the target was frontmost; the outcome was read back each time. |
| H-4 | The accessibility dump takes about 43 s per call and sometimes printed nothing on stdout; the launcher's own accessibility dump is empty. | The written capture file was read directly; launcher text was captured with copytext (Select All, Copy). Long stages ran under nohup with polling. |
| H-5 | `authkey.sh` ticked only 3 of the 4 kind checkboxes at the first keyed authorization, so the keyed row received 3 kinds until S4R. `blankauth.sh`'s scroll loop did not converge when the store-closed note moved the form. | Kinds were ticked by their accessibility centres after scrolling them into view. The fourth kind is the only difference between the S4 captures and the pre-sign pass. |
| H-6 | One click aimed at checkbox centres below the visible screen landed on the guest Dock and opened Contacts. | Contacts was quit with ⌘Q; nothing was changed in it. Every later click was made after scrolling the control into view. |
| H-7 | The plaintext-key scan cannot read `~/Library/Safari`, `~/Library/Containers/com.apple.Safari` and `~/Library/Cookies` over ssh (TCC). | Documented. MI-3's "Not Now" was confirmed with `security find-internet-password` (not found). |

## Evidence index (cited files, full sha256)

In file names, `<host-gateway>` stands for the VM's host-gateway address, as in the text.

| File | sha256 |
|---|---|
| `logs/host-dmg-sha256.txt` | `0e137158eb95fb0a82f4b0402baf35ef122e925ff5b7c33607353672117ebb51` |
| `logs/guest-download-sha256.txt` | `47cb3861b5c8b3e30854a71de1cb2665a64f6a374669b132ac074d6ce6473793` |
| `logs/install-verdicts.txt` | `9387724bdcb087b656aed525ca1cef99c7fbaf4d13d64e07b92a766b2909cf1b` |
| `logs/about.json` | `f2467d6bdb9080b11717a2bf598c0cca62161415c4b78eeaaec62ebb19f25831` |
| `ax/M-about.copied.txt` | `18060874057b97dc336279f73406378950c97f8c6d7a8fa83bcdaba7db5faf98` |
| `logs/baseline-mtimes-after.txt` | `e70df9a935028448aece1e191513576a0b400b33c0b23709dd3b70f7600096ad` |
| `logs/limactl-delete.log` | `04dc23b9f170b429b5270f0360949cd17fa88915c6bd630fd76e938a66a3418b` |
| `standin/keyed.jsonl` | `2faeec11ab84b1c05bf39b9aa5b924f1cba53058ec10ae60a57b22daa460086e` |
| `logs/key-scan.txt` | `a696cb432904a58a19cae1eee5786a43a47fe060aabdebaf23eb8f7d0373a960` |
| `shots/A09-gatekeeper-first-open.png` | `a90fbddaaebce02bf7ebfd11c8c9926e01d7f7bb30bc5ebe41148409f5d814b2` |
| `ax/A09-gatekeeper-dialog.txt` | `c69e5bb2c15d24079676ad884d542af410cc63dd3488c49a927a2d2fdae83047` |
| `shots/R01-reinstall-replace-prompt.png` | `6004a76dce348bb11bbeeca580f446dd7652396a72dd4c4ec655a2cac196c7cc` |
| `shots/R02-reinstall-first-open.png` | `63d2f402f965a7519091620e04d8278440bb4bf68642318a26c3593ab96ac97e` |
| `ax/R02-reinstall-gatekeeper.txt` | `c69e5bb2c15d24079676ad884d542af410cc63dd3488c49a927a2d2fdae83047` |
| `ax/R03-reinstall-check.copied.txt` | `6dafd5f499a1684eb41d621732b9a1e90719b53ad4d007f09d4288d5a2a694bd` |
| `ax/R04-reinstall-test.txt` | `c8ba6f6c6a02401b9257423c5fc5e580b7a8705bd7b2f69b53c1ee42085be879` |
| `ax/R05-notif-after-relaunch.txt` | `2143d67d99383008e5a728411c922ab314bed0b05ba92d7b7ccb854afca72f64` |
| `shots/A08-upgrade-replace-prompt.png` | `6014a50ef3d99dc39121aca60d74797c44f800955d15b83d39da6d1ca976dda4` |
| `ax/A13-agents-after-upgrade.copied.txt` | `9d70037989d79a16e769561e91d2491ef2b5cc95e18e0bef024c37fd3c4b4b8c` |
| `ax/A12-today-after-upgrade.copied.txt` | `243e0c1054fa0d7bf5e4657957c42f6a93129009f7d2e057c6094e47224fd23d` |
| `ax/A14-notif-after-upgrade.txt` | `197cfbad7986ce68b08cb21ec8149f877e9424dfc51524daa8592809fa9e45a9` |
| `keychain/01-after-upgrade-start.txt` | `903eb62371bcf2cc9ed19536e5705e22faf20a1ac687b79dbadbdd5cfef03c10` |
| `shots/K5-prompt.png` | `d223ed918777179a171dbc9f9469ccf7af625ce5de8c71d73eb253df236cb2f8` |
| `ax/K5-launcher-home.copied.txt` | `ffa73238f1ff355f1db3e4c8c7e0b50a7f3caf34f0114c97e9154772319fb8a0` |
| `ax/K5-models-closed.txt` | `6eada23a55bfe2c7f1d697d7992c006134031665507940b0965826961033e3fc` |
| `shots/K6-unlock-prompt.png` | `3ad44e90471de7a6a0f069dde7f2ef29184fe507e1e82f7c88bf92a6cf808b17` |
| `ax/K7-models-after-unlock-noreload.txt` | `1ad96a25c78298d30ffe76b182dba4f440aea043b6048c941d2b5a7d6e377a0f` |
| `ax/K7-test-after-unlock.txt` | `b683fe8ee8a39644175b6b9f8ed1cd2bf15f97ffc87575c93ad2e256ecd7f82b` |
| `ax/K8-WX1-after-unlock.copied.txt` | `6dafd5f499a1684eb41d621732b9a1e90719b53ad4d007f09d4288d5a2a694bd` |
| `shots/K9-wrong-password.png` | `19df2b9acb987ffdbeb949f27e3663e5b46ce3faff4970d51b9569878ba47c2c` |
| `ax/K9-launcher-home.copied.txt` | `8bfee07bd30ff17a291d8d30b6803731bdfc5daf32572694518e1d46cec13b48` |
| `logs/after-quit-1.txt` | `81808ab60307f6d2e5ff600ebe9ae4689c619824a97cfc985655f07edb9a01d9` |
| `logs/after-close-window.txt` | `ff7c3e58c5162b2452ac66e4877ad9d4bb32609e69b7991bc06781612f8e2c23` |
| `ax/A15-check-nomodel.copied.txt` | `0f149c1dd2229336897bbca9edd4c0d050aacdde01083ea377dda92e2fe5ba2a` |
| `ax/S2-launcher-check.copied.txt` | `6dafd5f499a1684eb41d621732b9a1e90719b53ad4d007f09d4288d5a2a694bd` |
| `ax/K5-launcher-check.copied.txt` | `edb86642b9c8caf29b43b86313fdff8d9fcd59b2bf3d067272e4e668a7d7da0c` |
| `ax/A22-WX2-launcher-connected.copied.txt` | `5c8826a457c77c51ba3f2513d2231ecb5f86e8959f15992f9c1b619aace489d8` |
| `logs/WX2-connect-timing.txt` | `0f1b7a2571fbda11d678dc956e5638e2eb4cbf7fd41198b9d5af56e578a4bb9a` |
| `logs/key-plaintext-scan-1.txt` | `a2dc2a2e7476add81cc5afed81292290da3f4f9c44353f38bfb6be307a3d83a7` |
| `ax/S4-models.vis.txt` | `83b6d8bc514cd5739b6dcb9d3e20aa02f8a533d860aea38950048ec4a9d5e27a` |
| `ax/S4-launcher-model.copied.txt` | `791b9d2c16c7e989a7199fadb2d24f7924fd919ab863d14fbcfdff20c3d6defc` |
| `ax/S4-sidekick-1.vis.txt` | `495dd57c62f43fa20fcd71d272fdd1759de450860152c4c088c572e2570b6ac6` |
| `ax/S4R-key-again.copied.txt` | `bbd941103e7b65d545916f1a6037964b8e621fcde3ccae3bde253a9320363d74` |
| `ax/IM-models.vis.txt` | `2a545351732550c82d19de706eab32c74ba47f8ac3fd072910a99d033f7410d8` |
| `ax/IM-launcher-home.copied.txt` | `0b9194803bcf4d23a4465b4a632ad35dce7a08756184a3b02191de39dfa475d7` |
| `ax/IM-launcher-check.copied.txt` | `02d7c84641f98202741e724711148986d66d9315457d353f8dc97115921476e0` |
| `ax/S3b-models.vis.txt` | `cca28907af099bfc88e68bc9d8bfb3a357e4a18df868cc3ab81e29cbe7ab29a4` |
| `ax/S3b-launcher-home.copied.txt` | `1c9de39d613483839e136a1f62319bbe6c70b07ad29ad11a975aa1eff6cf4731` |
| `ax/IM2-models.vis.txt` | `a5ffd81b83a8500c1f34f1c0b76d5bc5aed96eeef3e7d5e3652195741d9b352e` |
| `ax/IM2-launcher-home.copied.txt` | `654d653c320e1320d5afc87193f8cb01d8bd0c379b2ce86e58acc57202fed0cc` |
| `ax/IM2-launcher-check.copied.txt` | `ec1228e0d7dcfcc755203d80155025e93f2b91b1acdaeeb5fb8da15ebbff179c` |
| `logs/fdscan-IM2.txt` | `7e17a3ce2903c8cf60d4947e601b52088c4fd45682992817062204f361dbd2f4` |
| `ax/REC-models.vis.txt` | `fa0e554e654f54c2b2d46a27ca7b4a9e238a2978da1042612c2f9acdf74bbe1b` |
| `ax/REC2-key-again.copied.txt` | `bbd941103e7b65d545916f1a6037964b8e621fcde3ccae3bde253a9320363d74` |
| `logs/F1-edit.txt` | `8465111d70ea947016f5efe0dd7366370276956d6d5a9962950a702587a963b2` |
| `ax/F1-models.vis.txt` | `5b7bda43a5b5a6f8515c753ff9a8b3393b998a367a16f887385c6a109d67f806` |
| `ax/F1-test-http___<host-gateway>_18191_.vis.txt` | `53fc274f9aee643d7d3f3963a6c8a69be62aac713d0737921f636270776b2f13` |
| `ax/F1-launcher-check.copied.txt` | `493f556b8da13473dee7efdd37818d7d56b156d2c8d7f9a782eb527db7438472` |
| `ax/CTL-models.vis.txt` | `2a545351732550c82d19de706eab32c74ba47f8ac3fd072910a99d033f7410d8` |
| `ax/CTL-launcher-check.copied.txt` | `edb86642b9c8caf29b43b86313fdff8d9fcd59b2bf3d067272e4e668a7d7da0c` |
| `ax/CTL-launcher-home.copied.txt` | `d5486078897af0371430370b02abf6e80ed0a6902f6292efc961c3810a41ba28` |
| `ax/S8K-result.txt` | `cee406b0b77b509c8538ece66411bdcbb87bfca232ccca40636c80891e393eeb` |
| `ax/S8K-saveanyway.txt` | `d165a01ba4ad70a4c7398363b9897111cfd644671c1d78f8b1c31fe0acd70499` |
| `ax/FDA-models.vis.txt` | `a5ffd81b83a8500c1f34f1c0b76d5bc5aed96eeef3e7d5e3652195741d9b352e` |
| `ax/FDA-launcher-model.copied.txt` | `62ee98c627b03fd91f5615412d7ceda6c0b646ca7cb2730f7e0c946802f4721e` |
| `ax/FDA-launcher-check.copied.txt` | `baf0d26f30ab8c614a2f0b1cabaac3942d60c10ff701dfe4bd074ea776777b24` |
| `logs/fdscan-FDA.txt` | `5ab1e31590fb861d6a320e2760d3baf4dd2bc59530372c7f8485859a782f1f44` |
| `ax/FDC-1.txt` | `1bbc8ed24baaa7eb9e5393a42a0feed2cf0936a01a4463cb05dfbc69756108e8` |
| `ax/FDC-2.txt` | `de87eca2631a614b7fdca54581ec60bc59ded9976baae96e67b73bf69dabbc69` |
| `ax/FDC-launcher-model.copied.txt` | `5a504d2ab11d51b60d7b477803ba56aa338b739f0bfb6b4b08b8dace26ee22fc` |
| `ax/FDC-launcher-check.copied.txt` | `16c9cbef3726d102c35165dbde46ce3d71abb3f0db171b07c175737d275680f1` |
| `ax/WC7-authorize.txt` | `af59708fc66b2df8611f55c157137596f3d55b6d7873acfac290f9897032afdc` |
| `ax/WC7-models.vis.txt` | `77db94cdfd8cde7563ef1b88f9568fb09e255a102c171052211df557b5b0a101` |
| `ax/WC7-launcher-check.copied.txt` | `86827fb0ddb951682c71ca4870878e69421f5358770a61405872de7094013c93` |
| `ax/WC7-launcher-model.copied.txt` | `b16e8c4f1c8644c4ccfa8a37d973d3b41c85fbd29803ca1dc229b31c939ea937` |
| `ax/REC3-models.vis.txt` | `d66ed238430f4b97c199560770b2c843a673dfc944fc9f7402e96cecc4fe0da5` |
| `ax/REC3-launcher-check.copied.txt` | `86827fb0ddb951682c71ca4870878e69421f5358770a61405872de7094013c93` |
| `ax/REC3-key-again.txt` | `c97778d87df7f6567f7d44976dc68bd8c31987018f68e98427bf363e3a05d1fa` |
| `ax/S8r-1.txt` | `8a2015d195edc9e1c8459bc6dce4eb875645cb75e48c1602d11d83dfb8c13dc5` |
| `ax/S8r-2.txt` | `2239748b407a9a0fb7125c89831cebdd6091ce4c0a902fd37d4ab0b29f4abfc4` |
| `mcp/Z1-ga-request-install.txt` | `9455a0698cb1b198ef90f4e70687e04fae9964eeb92f20dd5e0cb66c51de1ebe` |
| `ax/A23-approval-review.copied.txt` | `18f2f124483cf8313294dc7b98231699d9c8b8570bc2c6b1e9b445af37a196aa` |
| `ax/A24-after-approve.copied.txt` | `0a30fc1f5ebbf214c93b1a215717b673ec5cfd542e18009e4f50535b628bd251` |
| `mcp/Z2-ga-state-add.txt` | `bef1da789008fa2fd054a66f8ba80d1a3377f353398ad45bb0b9a93b645cb964` |
| `ax/A25-approvals-after-record.copied.txt` | `212c1fcb06f75097a9f8ef2de374d5b78a97a73813721ce1c236b4b469479f45` |
| `ax/A27-app-records.copied.txt` | `2f5f909c2304fc7dc4caeb938a82105feb11078bc095a27a37a20018cd69a2ad` |
| `mcp/Z3-launcher-agent-state-add.txt` | `7459e0136952f2307407f272cce4ac1cc119b6164b67fe590db53a6b448bf428` |
| `mcp/Z3b-launcher-agent-request-install.txt` | `cb2e7f1012c17ef0b45fc6b3a21fe3f8f247f513c138ae7f8d25f8288203e26e` |
| `mcp/Z4-ga-missions-list.txt` | `62511b872b12ec5682c65f33c066d9a3bde930650ffb82e3b47a2619217af0cb` |
| `mcp/ga-agent-tools.txt` | `be556e1a3d8db63781f919655d5cbaa0edc5ac653bc303fd6c96e30140de3f66` |
| `mcp/launcher-agent-tools.txt` | `bae9278afe43892da72d17723822add230ed01b1fb23bbb951c1fd65f5921a26` |
| `ax/WC7-launcher-home.copied.txt` | `16c9cbef3726d102c35165dbde46ce3d71abb3f0db171b07c175737d275680f1` |
| `shots/K03-launcher-tab3.png` | `7f1e9ac9ae540714b0642f5322ec053b0da92cb9a59bdb6393f2894bd480e9bc` |
| `ax/MI2-page-after-close.txt` | `18476c9253bc317aac2f208df5e48483559e0ebb540cd0e3a015790a17d3f8e7` |
| `shots/A20-MI3-after-navigate.png` | `ba9a0e589fccb67affefc4ffd96a60a5a7dda34f3effc08600592b120c9d195b` |
| `ax/A20-MI3.txt` | `07ec7457d6701ffba777f5d02eb71ecef0976dd9badc945043c0cfe281307a44` |
| `ax/REC3-MI3-save-password.txt` | `caf6ea01270e20c38fd94e1035ace3edb5edf470221ee7f1219f841cf2acd555` |
| `logs/uninstall-leftovers.txt` | `e896af287ea5638b0b4b33904e0b5069ec32a9080e498546276358788cc243f5` |
| `ax/M-retention.copied.txt` | `27f159c986ffdf215d18ab44b4ae89552c52dd33780b5a1659eba66a75e9243c` |
| `ax/A19-keyed-authorized.copied.txt` | `aa36ef46cb30c1b457068b0737ee23acb9c7fe72f918af2147ae5c62dcdc5ec5` |
| `ax/S2-launcher-model.copied.txt` | `5b5efb96e42cdb263f243ef7fa35aac28bb21c7dd044302d22e6e5e8af5adaeb` |
| `ax/M-launcher-apps.copied.txt` | `e3ae62807e4fd950954cfe068e6ffe3cc540bb87097be626375b6b75615cd8a0` |
| `ax/M-notif-ax.txt` | `5358370df69b93248874f5f37287c897f84c809d703b2b9ac38482cc744ef2ae` |
| `ax/FDA-sidekick-1.vis.txt` | `97315bb690d658c5c1d1da30f9e61b7da64b9f184bdb2de59f982ffe5163cde9` |
| `ax/A18-local-authorized.copied.txt` | `6fcf20241df9314921304bdd31aa34d4880188bebcaa60bce9cfe1c4cf12163d` |
| `ax/A21-launcher-agents.copied.txt` | `4d6f903bb9dcce0cf60cc46719319ac918f9ec5921525f1a69d86fddffaef75b` |
| `logs/sidecar-pyz-all-modules-signed.txt` | `285d6e16e6a7e425b13cc67cf0e285a75868af64ad89e3358e725b66548cb8ba` |
| `logs/sidecar-pyz-modules.txt` | `ec6a1981f8e17e2c09a3e91cacd089064731908dca4b61ef4b02e7970ea90a8d` |
| `logs/sidecar-ui-files.txt` | `5b3a291dd4d9e21f3c61b3f9614e71dd46fa888c07d1ecacc706f4bcf4ad7a55` |
| `logs/ui-asset.txt` | `507bfd8c98ba2c63f4e56ad3ec630d8b2121caf418158818daa6ac0a9813fb71` |
| `logs/sidecar-env-names.txt` | `7a3608b535e974cbbc3b657a911c72223ba640506da76fc71278e91b8241b27f` |
| `logs/route-probe-unauth.txt` | `0672e7b1f1751239a6d3aa8b2223a3dc0cf2f0bf7a3f91bd4bedeb7114ae6aec` |
| `logs/ui-interactive-strings.txt` | `3c8312ba19958299f677ff6de2018899a6f53a6f73b58ea73446580bfce74008` |
| `shots/K00-keyboard-navigation-on.png` | `6cb96a28b72bdc9bfd1cc7f3565c4ecc7fd31553244af12cdbc0b6295f38b246` |
| `ax/K00-keyboard-settings.txt` | `98b1dc1e7bdfd713cf6a3de6920845417c53c3e2143adf87a91740e0ed69b69a` |
| `logs/keyboard-pass.txt` | `7ad2a10558f02a177e8dc7910c1c40c262b2bbfedda946f0c5a689882058e857` |
| `ax/K04-launcher-space-check.copied.txt` | `16c9cbef3726d102c35165dbde46ce3d71abb3f0db171b07c175737d275680f1` |
| `shots/K08-web-tab14-focus-ring.png` | `430e2b32e865039c7ae0540fd26c786217a5a50546af150d823f9953a5a4f81b` |
