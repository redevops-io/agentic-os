# Real-build UI audit: Agentic Apps R0-prime_0.1.12_amd64.AppImage (Linux AppImage, x86_64)

| | |
|---|---|
| Installer | `Agentic Apps R0-prime_0.1.12_amd64.AppImage` (137284088 bytes) |
| sha256 | `7cabe2762792d885ae40e627b6f8d9859728823f61c880692b3de00ccbeeceaa` |
| Origin | native-packaging run 53044293557 at the freeze commit, `release_state=release`; artifact `redevops-ubuntu-24.04`. These unsigned Linux packages are the final release bytes. |
| Release | desktop 0.1.12, the requalification freeze `29e29c73` (PR #1351, merged to main) |
| Source commit | `29e29c73fc8e2941f107db9954f6d668b0a6640e` (tree `2734f86c5b9d4daf16ef39cc7ccb3f0c0145c5b8`, 0 dirty files) |
| Auditor | independent agent (Claude). Independent human review was not available this cycle. |
| Harness | `packaging/acceptance/ui_audit` at main `13561f69`, mounted read-only in the VM, plus the hand-run B8-01 and audit step scripts of this cycle (listed in section 2) |
| Result | H-1 and WX-1 pass (WX-2 not reachable without tauri-driver; it passes on both arm64 installers); B8-01 statuses are true in every state run. No Blocker and no Major. 10 open findings (5 Minor, 5 Cosmetic). |

## 1. Build identity (from the installed bytes)

The About record shipped in the AppImage (`Licenses/about.json`, schema `redevops.about/1`, sha256 prefix `59a63ea5`) reads, before any audit step:
build mode `distribution`, `release_state` release, platform `linux-x86-64`, source commit `29e29c73…`, tree `2734f86c…`, dirty files 0, launcher version 0.1.12 (product record),
UI bundle pin `v0.5.27+12d43f51` (artifact sha256 `b75d19f350264e656502ee82e0d04999913a007e4f2e34c7ce1afc825038fb3b`, verified against the wheel), notices 451 components. `x-ai/about.json` sha256 `59a63ea51a98f114d5f345da41a3619c6c66964b8745e3b4c8828fed5def52e6`

Legal slots (read from the frozen payload on the controlling machine): every LEGAL slot is `approved-verified`; `source_access` is `offer-recorded`; `SOURCE-OFFER.md` names the commit `29e29c73` (3 mentions);
`THIRD_PARTY_NOTICES.txt` lists the context-runtime 0.7.5 component. 

Binaries in the mounted AppImage: agentic-r0prime `3ee76325…`, rails-mcp `bb734f37…`, redevops-sidecar `353529d9…`, each equal to the controlling machine's extraction of the same file. `x-ai/ai-mount-bin-sha.txt` sha256 `d35167d07d84bec1c7aebe00b0370cca8cbeb990f991f6a5a518517f3b3206b9`; `x-ai/install.txt` sha256 `625c6db1c32da3a302cc9254277302d75a637ac2a0b65c6edcc5d4cbbc36cfa8`

## 2. Environment

- A clean Lima VM cloned for this audit from a fresh base: Ubuntu 24.04.5 LTS, kernel 6.8, QEMU full-system x86_64 emulation (TCG) on an arm64 host, one VM at a time. Emulation makes every step slower (the first Firefox start took about 40 s); no timing finding is drawn from it.
- The base has no tauri-driver and no WebKitWebDriver, so the launcher was started as a user starts it and pressed with the mouse (xdotool), and its words were read from screenshots (as the amd64 part of the B8-01 confirmation did).
- The AppImage was placed in `~/Applications` by `linux/install.sh` (sha256 checked first), made executable and started by running the file (`linux/launch.sh`). xdg-utils was installed first (on every Ubuntu desktop; an AppImage cannot declare it). The base has no libEGL (`libegl1`): the AppImage was first run without it (L-15), then libegl1 was installed (present on every stock Ubuntu desktop) before the first Start & open.
- Notifications were set to do-not-disturb from the start, and before the upgrade pass the guest session's notification daemon was stopped (see the deb amd64 record, H-4), so no notification could cover the keyring prompt.
- Session from `linux/session.sh`: XFCE 4.18 on Xvfb, a systemd user bus, the real gnome-keyring 46.1 Secret Service with a login collection and the gcr prompter, snap Firefox 162 as the default browser (Marionette on 2828), xdg-utils.
- Model servers are local stand-ins (`common/standin_model.py`): a keyed one on 127.0.0.1:18443 (dummy key in a file outside the evidence folder, logged only by its fingerprint `60620e3d2f83`), a keyless one answering as Ollama on 127.0.0.1:11434, a keyed one on 18444 for the variable-named row and two on 18445/18446 for the error paths. No hosted model, account or real credential was used.
- `scratch_instance` is false: the app instance is the normal per-user one on a clean machine, with the real Secret Service. Credential deletions (FD-a/FD-b/FD-c, the wipe before the upgrade pass) were made only inside this audit's disposable guest, after `fdguard.sh` checked the host name, the virtualisation and the target paths.
- Drivers: `packaging/acceptance/ui_audit` (main `13561f69`: `linux/session.sh`, `install.sh`, `launch.sh`, `browser.py`, `secret_service.py`, `common/standin_model.py`, `mcp_call.py`, `evidence_index.py`) and this cycle's hand-run scripts (the B8-01 set `b801/` as used for the 29e29c73 confirmation, with the guest-name guard adapted, and the audit steps `ua29/`). On this VM the B8-01 steps ran from `ua29/xai-b8.sh` and `xai-fda.sh` (`b801/f-amd.sh` and `f-amd-fda.sh` with the launcher started by running the AppImage file), the setup and L-15 from `ua29/xai-setup.sh` and `l15.sh`, the journeys from `ua29/jrx.sh`, the closing steps from `ua29/xtail.sh` and the upgrade from `ua29/upx.sh`.

Evidence passes: `x-ai` (clean: L-15, H-1, WX-1, the amd64 B8-01 set and FD-a, journeys, authority, packaging, restart, sweep, removal) and `x-ai-up` (the same VM after removal and wipe: 0.1.11 GA AppImage, file replaced, H-1 on the upgraded app, kept state, U-states, the 0.1.11 agent's tools). Each pass folder has a `SHA256SUMS` from `common/evidence_index.py`, run inside the VM with the dummy keys and the agent token files as `--secret-file`; it found no secret and no unredacted launch code. A scan for the dummy key's text in the app's data folders found 0 files (`d-plaintext-scan.txt`). Screenshots and raw evidence are not committed; paths below are relative to the evidence root.

## 3. Retests

### H-1 (watch item): does the browser open on the FIRST Start & open?

- Clean install (libegl1 installed first, see L-15): launcher window up 7 s after the file was run; Start & open pressed once with the mouse; **browser up 40 s later** at Today (1 Firefox process; the first snap Firefox start under emulation). PASS. `x-ai/c00-first-start.txt` sha256 `d4101ff7017be5986e9553263cedd024d80a0eee405114bac4666cffddf6fd7b`; `x-ai/shots/c00-L4-after.png` sha256 `822979b3ad7664ad6d3dae9971309b00d775d8e158d1cd2694fdb20cc91c5e75`
- Upgraded from the 0.1.11 AppImage (file replaced, Firefox closed first): launcher window up 6 s after the file was run; **browser up 27 s after the first press**. PASS. `x-ai-up/up0-first-start.txt` sha256 `73a418288accd92cdf58e9ad8d6dbc8c718e9fa315a0fb4301f28b9ec780e5d4`; `x-ai-up/shots/up0-L4-after.png` sha256 `796c473dfa098229849003b4e84e4217aa5c2fe35cb17eb2e8dfc8a1113f3449`

### WX-1 (launcher › Check this device, the llm row)

- Nothing configured: "llm : No model is chosen yet: Sidekick answers only from this app's own help and your documents, without a model. …". PASS. `x-ai/shots/c00-L3-check-launcher.png` sha256 `5147e2124c45ff8f25b9883c7ad75e2c04cc4275fce7fd47097033553ad63043`
- Keyed in use: "qa-keyed-1 at http://127.0.0.1:18443, selected in Settings › Models. key: saved, encrypted, … it can be read now. …". PASS. `x-ai/shots/wx1-keyed-L3-check-launcher.png` sha256 `47f60799ecd0da2f8216fd0973ea0830dbcbb1238c7b4fda2e6ffc09ca4b5375`
- Locked + cancelled (S3a): "… but it cannot answer now: its key cannot be read (the app's credential store is not open). …". PASS. `x-ai/shots/A-S3a-L3-check-launcher.png` sha256 `acb4c2a920cf375f1516066862512c772b0aceeb8469eadcc1d86e89d685dd1f`

### WX-2 (launcher › AI agents › Connect)

Not re-run on this installer: the launcher's AI agents view needs tauri-driver, which the amd64 base lacks. WX-2 passes on both arm64 installers (same launcher source and texts).

### B8-01: model status, configured versus available (owner decision B8-01)

Every state was set up on the installed app and read on all surfaces (Today, Overview, Your context, Settings › Models with Test, Sidekick, the launcher's Model view with Test, and Check this device). The table gives the web status of the selected row and the requests the stand-in logged in that state (a request only happens when the app really sends).

| State | What was done | Seen (web status of the selected row, and the pill on Models and Overview) | Requests at the stand-in | Evidence |
|---|---|---|---|---|
| S2 | keyed row authorized (typed key), open | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 10 (key fp 60620e3d2f83) | `x-ai/shots/A-S2-web.json` sha256 `c67fadb05d74eeb893d85cd5a4bedf2e54acd9f5f707b02276bfcbdd35df5467`; `x-ai/A-S2-standin-keyed-delta.jsonl` sha256 `c6f4d21d73e50eb3685bc765c863c9ed8b87782e8b6b1fbced5c6e739bac201b`; `x-ai/shots/A-S2-L3-check-launcher.png` sha256 `40493a1fefdddc009d279a6280dae34b85c2d9b526738d1b954a77e99fabd3d5` |
| S3a | keyring locked at start, prompt cancelled | `key_inaccessible`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `x-ai/shots/A-S3a-web.json` sha256 `5a13a36161236bec970b3ea5325f02fb54028b950967245d9004ce903aff4547`; `x-ai/A-S3a-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `x-ai/shots/A-S3a-L3-check-launcher.png` sha256 `acb4c2a920cf375f1516066862512c772b0aceeb8469eadcc1d86e89d685dd1f` |
| S8b | blank re-Authorize with the store closed ('Save anyway') | 'Its saved key was kept.' | — | `x-ai/shots/A-S8b-reauth-2-save-anyway.txt` sha256 `9704a62a827534e568899866d413456fdfcd537c50ea63758cf975c2bf40b977`; `x-ai/shots/A-S8b-after-items.txt` sha256 `20316b6cc7e9cd3037762404c79f1335c72bf3a036bae2dd1778360e05b85296` |
| R | Today open while closed; Start & open; unlock; watched, no reload | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 8 (key fp 60620e3d2f83) | `x-ai/shots/A-R-web.json` sha256 `e2454c800b955b7a940b5c54783e685c86a8fd0d5f48ccbdb30bc193234357f4`; `x-ai/A-R-standin-keyed-delta.jsonl` sha256 `4d84fce8fd636d158e98f8ddd3d398d2e9c3d2c13f5f78d7147e455f45fc7ec6`; `x-ai/A-R-page-watch.out` sha256 `137255284581f4f4f6e51006102a27a7df6ef18adfc3dd22a5835eee4bb5b2a3` |
| S9a | kept-key row at plain http outside, open | `https_required`, key `readable`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `x-ai/shots/A-S9a-web.json` sha256 `1dd95646c6aa70808fe5d119e31d1dfd54632253f0e20672d18b9b8140b498b5`; `x-ai/A-S9a-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `x-ai/shots/A-F5o-reauth-1-authorize.txt` sha256 `c4e1f6bf88291d80977f4c3f43b1ac982e1d8a95e4e37f7b95772b0d6cfd6678` |
| S9b | the same, closed | `https_required`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `x-ai/shots/A-S9b-web.json` sha256 `c4321cda237a246073ad9593e9d48d5d98ca62a925c801eb4d35ab7d876afbef`; `x-ai/A-S9b-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `x-ai/shots/A-F5c-reauth-1-authorize.txt` sha256 `3b8560a30cede81d9ad69b6d5ede4d44bac556582d492a1ce7aaeeacd1bb029e` |
| R8 | row back inside, unlocked (the key kept by S8b) | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 1 (key fp 60620e3d2f83) | `x-ai/shots/A-R8-web.json` sha256 `0abd4bbef3bd2989c015d3365d772646035adb8d9e72e3fefaba84aa0e4f8174`; `x-ai/A-R8-standin-keyed-delta.jsonl` sha256 `ce71ae305bb25a69e5f4f904be6b4f466e500d3c886ce0e0ea585322fb8e339e` |
| S8f | re-Authorize with the remove box ticked | 'Its saved key was removed.'; the row is kept with key_stored false | — | `x-ai/shots/A-S8f-remove-2-save-anyway.txt` sha256 `9ec65205b91790f52ef25e232a4f549a15b716d36e0a230f96e33803baeb3fc7`; `x-ai/shots/A-S8f-after-items.txt` sha256 `0cc904e73ea5b907a9bcc625411edb669511b41c89dbce710f361ad3a55f27f3` |
| F1 | row naming OPENAI_API_KEY, started without it | `key_missing`, key `missing`, key_stored false, answering none; pill 'Selected · key missing'; launcher: 'its key is missing: the variable OPENAI_API_KEY is not set for this app' | 0 | `x-ai/shots/A-F1-web.json` sha256 `44fd60c1a78f4f6f4e3194a59eb1f19e19049b1c6c9c072849b509ccb0edf6aa`; `x-ai/A-F1-standin-env-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `x-ai/shots/A-F1-L3-check-launcher.png` sha256 `adee36679b3fb5e30e5c2df2a1a2f0848f53261866b196469b05dcf98fc8bd92` |
| FD-a | the row's encrypted key file removed (item kept), locked and cancelled | `key_missing`, key `missing`, key_stored true, answering none; pill 'Selected · key missing' | 0 | `x-ai/shots/A-FDa-web.json` sha256 `9d64c4432192ca5d4ce806b9e4ae88d0d3269a3bf40f53fa76af5b8411ab54a8`; `x-ai/A-FDa-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `x-ai/shots/A-FDa-guard.txt` sha256 `b8430f2c2c4b04eab1cb8287c3071988acf24eeefcbff99be25c2a6b79fb287a`; `x-ai/shots/A-FDa-L1-model-launcher.png` sha256 `a8db18d61c3901e9c45fbcdba139527c031f8f789f8ee64a3a2a2a7aa9d76779`; `x-ai/shots/A-FDa-L3-check-launcher.png` sha256 `cdd36ba87c2fa2c958abf1ecd4ab0ca7333e1e3c0a4b1cb03e72fc21f51c7400` |
| RFa | unlocked: the key is missing | `key_missing`, key `missing`, key_stored true, answering none; pill 'Selected · key missing' | 0 | `x-ai/shots/A-RFa-web.json` sha256 `a558aa73a0c2cd7210884865a3c7f983ae2910dfd52986e998649553b3720b5b`; `x-ai/A-RFa-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| RFa2 | key typed again, Authorize (test only) | 'Authorized http://127.0.0.1:18443. … Test: The model answered.'; a new encrypted key file is written | 2 (key fp 60620e3d2f83) | `x-ai/A-RFa2-standin-keyed-delta.jsonl` sha256 `71eab773874b84b2461158ae2d8bfab48d76bfdae2b1fd7ed91ba2c0f5e81918`; `x-ai/shots/A-RFa2-items.txt` sha256 `5bc784e97e81484307770c1b70005c7197ad9fb59022f255ff001a161007fc5d` |
| U2 | upgraded; the 0.1.11 variable-named row (OPENAI_API_KEY), app started WITHOUT the variable | `key_missing`, key `missing`, key_stored false, answering none; pill 'Selected · key missing'; 'Selected · key missing … the variable OPENAI_API_KEY is not set for this app' | 0 | `x-ai-up/shots/U2-web.json` sha256 `f9e203232b99e61efef83cb4eac5a873f731830b1b16cba5de1e0e51c5f1297f`; `x-ai-up/U2-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| U1 | the same, started with the variable set | `none`, key `readable`, key_stored false, answering this row; pill 'Selected' | 8 (key fp 60620e3d2f83) | `x-ai-up/shots/U1-web.json` sha256 `022f7a9b72469edd0c4a260aeb07858f753850b99e5351c9a93f3788e5ea329a`; `x-ai-up/U1-standin-keyed-delta.jsonl` sha256 `bfda393ca5473e0a27a161b2da373b48877464ea9325b362f5f20b21abdfa00c` |
| UK | a key typed in 0.1.12 Settings › Models, Authorize (test) | 'Authorized … Test: The model answered.' | 2 (key fp 60620e3d2f83) | `x-ai-up/UK-standin-keyed-delta.jsonl` sha256 `bfaa6316e182ab7a0254b801f512a84dd7c662e2481279e1d849658887bd3f3e`; `x-ai-up/shots/UK-auth-a1-after-authorize.txt` sha256 `418410075acd335a24b3a8c2f3e30ca73f21b45385a7f83b9fc3b2e01f13eb1a` |
| U3 | keyring locked, unlock prompt cancelled | `key_inaccessible`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `x-ai-up/shots/U3-web.json` sha256 `5e096613d173212ea88f6a5cbbe42b5066431612c5d2332348f89880c88dc798`; `x-ai-up/U3-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| U-R | unlock, Start & open: the kept key, no re-entry (same row id as U3) | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 8 (key fp 60620e3d2f83) | `x-ai-up/shots/UR-web.json` sha256 `ce9d3e3ea48d0d5d07741949f280688a3b161c78954e92745926f5c08ffd5981`; `x-ai-up/UR-standin-keyed-delta.jsonl` sha256 `212561a0c8e8ec5aa540f32061b8be7d15caddccf796f9b86a8e5c3bc43154cb`; `x-ai-up/shots/UR-items.txt` sha256 `31613d6ee3d6d09249a4829e0d9bb419e61ac85603fc672be32237fdfe4854b7` |

Every status matches the other three installers. `fdguard.sh` printed 6/6 checks before the FD-a deletion. The launcher's Model view and Check this device were read from screenshots in each state.

### Earlier Linux findings (20c9a0cf audit)

| ID | Item | On this installer |
|---|---|---|
| L-1 | launcher silent after a cancelled keyring prompt | fixed |
| L-2 | 'opened in your browser' when the opener failed | not re-run here (seen on the arm64 deb) |
| L-3 | raw UTC ISO times in Source health | still present (open below) |
| L-4 | removal leaves data and keyring item, unannounced | still present (open below) |
| L-5 | hosted key advice while a local server answers | fixed (WX-1 above) |
| L-6 | 'keychain' on Linux | fixed |
| L-7 | refused key framed as not a model server | still present (open below) |
| L-8 | ⌘K hint on Linux | still present (open below) |
| L-9 | 'N of 4 left' above five steps | still present (open below) |
| L-10 | 'Release, release line r0-prime.' | still present (open below) |
| L-11 | About / Legal counts and internal path | not re-run here (About view needs tauri-driver; arm64) |
| L-12 | other product names | still present (open below) |
| L-13 | contradictory banners after the app quits | still present (open below) |
| L-14 | launcher 'May read:' for write and install grants | not re-run here (launcher AI agents view; arm64) |

### Known list (confirmed, not re-reported)

| Item | On this installer |
|---|---|
| F-L1 (a row allowed but not selected reads 'Allowed, not selected', `needs_consent`) | not re-run here (arm64 deb) |
| N-FD2 (launcher hint 'Leave it empty to keep the key already saved for this address and model') | present (launcher Model view) |
| WC-1 (by design) | as designed |
| WC-2 ('Test it there' in Sidekick's FD-a answer) | not re-read here |
| F1 (a row naming a variable, started without it: `key_missing`, 'the variable OPENAI_API_KEY is not set for this app') | present, truthful: see the B8-01 table |
| MI-13 analogue (quiet hours kept only in 0.1.11's page storage) | seen in the upgrade: quiet hours show '—' after the upgrade; 0.1.11 had lost them on its own restart already (section 4) |
| CO-9 ('it answers your questions' while the key cannot be read) | fixed: the keyed row reads '… selected in Settings › Models.' and, with the store closed, '… but it cannot answer now' |
| CO-10 (About component list: 'Projects UI bundle (agentic_os/projects_ui) 0.8.8' and the '… local macOS candidate …' note, on Linux) | not re-run here (About view; arm64) |
| WF-1, O-1, O-2 | not applicable to Linux |
| Interactive views in the bytes but not reachable on the desktop | confirmed, not a finding (section 6) |

## 4. Journeys

- First start: H-1 above. A second run of the file raises the one window (1 process, 1 window). `x-ai/c00-second-launch.txt` sha256 `0277ea7efb5f927cdf2784471daa5a598b1f67c5fc5ccda560650945e28b4fad`
- Model: local detection "Ollama at http://127.0.0.1:11434"; keyed address authorized with its test; Security names the Secret Service. `x-ai/shots/d10-local-detect.txt` sha256 `0f814b4c9254e3417bcc3a84c5b772904b1646850b83488eca0272aa8a698511`; `x-ai/shots/d11-keyed-authorized.txt` sha256 `0f814b4c9254e3417bcc3a84c5b772904b1646850b83488eca0272aa8a698511`; `x-ai/shots/d12-security.txt` sha256 `b40a8d1cfb8daf138dbc2ed8273a2b47ae34c8c362fc139dc8bf62ce24fcaa9a`
- Folder 'Added QA Notes: 1 indexed · 0 skipped.'; Sidekick answered citing "[1] plan.txt:1-3" with "The Lisbon office opens on 3 March 2027." and the budget line; the quoted lines show under the citation with no click. `x-ai/shots/d13-folder.txt` sha256 `e9092939d22815b123ff73345eae96667a6667457b65465d2779e39167b31383`; `x-ai/shots/d14-sidekick.txt` sha256 `922c29631354c060979eb01c17022bfd1e38025e281eb7248c53575e231e57ad`; `x-ai/shots/n6-answer.txt` sha256 `63541f6b6931077565ade314751926456916dc9134117757d67f00e629b1992f`
- Agent connected in the browser (apps.use, apps.install, apps.records.write); reminder "Reminder for Sat 2 Jan, 15:30." (local time); quiet hours 22:00–07:00. `x-ai/shots/d15-agent.txt` sha256 `f9e35b2d4baaf8592b441dc3eba420633a0f85f2bed18ea8ff4d252e9078f441`; `x-ai/shots/d16-reminder.txt` sha256 `86042187d8838e587504882b5cfa11fd7170fb778314de6eb80b2300ff8c490f`; `x-ai/shots/d17-quiet.txt` sha256 `6ac8db5206610b8cd58f05cf2d4565397e611711873a81d3880c06ef5f4fabc5`
- Restart (close the launcher window: 0 launcher and 0 sidecar processes left; relaunch, Start & open): reminder, quiet hours, agent, folder place, the approved application and the model key are kept. `x-ai/shots/r1-today.txt` sha256 `0830a70fee64465d412399e4ce4d499c728a246d360a3f935b61f40c9c919702`; `x-ai/shots/r1-notif.txt` sha256 `2c5779a7b65ddc0d809ab395f04e1295eb0c7c95abff30ef5021c87d9283b552`; `x-ai/shots/r1-agents.txt` sha256 `ef49aaff62d10a19a90472741eb8721f8d574e6e9c4386dc4cc64144016e9e6c`; `x-ai/shots/r1-folders.txt` sha256 `8720bd544d979a605577927703ed0b5f4bcf6187da4198cdb77a74eca08f16f8`; `x-ai/shots/r1-approvals.txt` sha256 `436008225feae65f3bc3dbd43bc48da3e40404dd887f1eb122888a7c60e605e8`
- Layouts at 1228, 768 and 500 px (Today, Approvals, Settings › Models): no horizontal overflow. `x-ai/shots/ly-mobile-approvals.txt` sha256 `0e95b0444be9e610d2f856594ea859aa450d96feb677906cab0af5fa03dddd56`; `x-ai/shots/ly-tablet-today.txt` sha256 `08ca7e08831ad519e32b42784fedd7914bcc00190e9c8be15948cc1baa78bc55`
- Error paths: wrong key "… did not answer like a model server: The server refused the key (HTTP 401). Check the key." (L-7); unknown model "… (HTTP 404). Check the model name and the address."; a hosted address asks for the outside-the-boundary confirmation; server down: Test 'Did not answer' and Sidekick "… could not reach its model … No answer was made up in its place." `x-ai/shots/e1-wrong-key.txt` sha256 `55c5b8d506538223f2843378767573aeb29cfac3b3d2ffd489edea066b8bda99`; `x-ai/shots/e2-unknown-model.txt` sha256 `7fd945a9ec67d6409259da7ebec3f39f8052c7ec1c9ee5041bc19ebd74c73655`; `x-ai/shots/e3-hosted.txt` sha256 `09762de3e85e654f6dc09837dd2dd581128b122a5c23404c8c0a0f03a1fb552f`; `x-ai/shots/d103-server-down-test.txt` sha256 `d12a5e611f2988e672ea02768550ed351051e8d5ffd9af4c6c7cab6dc19ebad9`; `x-ai/shots/d104-server-down-sidekick.txt` sha256 `c38e67135e8a390ae0202866ba89b73d137ae569aacefe37e3de871d0f5ae242`
- Revoke: "Revoked. Nothing more goes there, starting with your next question."; the row's encrypted record is deleted. `x-ai/shots/d106-revoked.txt` sha256 `983c854d676eb029dbcc9a5b60249ac02988b7bceed07222d4f801e7733969e9`; `x-ai/shots/RV-after-items.txt` sha256 `0e0fc6eef86f708926d85a3e490e947b4bb24ae2198ea09fe8c7cc9891eb0cf3`
- Sweep of every sidebar section and tab (57 views and tabs): no error, alert or stuck loading. `x-ai/shots/S1-sweep.json` sha256 `4c4f104bdfc0423290e738d3d14f5c28598ba3f6685bd1a427b3f57ae9ccb7bb`
- Removal (the AppImage file deleted): data folders, agent token files and the keyring item remain (L-4). `x-ai/d-purge.txt` sha256 `7aec562bd0d4d15daeaa26130b4241f72940006dd962b19b2e704f3c4489ffbc`
- Upgrade (the 0.1.11 GA AppImage file replaced by the 0.1.12 file in ~/Applications; `Agentic Apps R0-prime_0.1.11_amd64.AppImage` sha256 `83fe1bdf87747494e13e6bc07d7ea65af3fefd0937dffa1247d3ba80b80ada42` equals the digest published on the 0.1.11 GA release). 0.1.11 state made first: a folder place, a reminder 'tomorrow at 15:30', quiet hours, an agent `qa-agent-0111` with apps.use, apps.install and apps.records.write, and a keyed model row whose key is named by `OPENAI_API_KEY` (0.1.11 on Linux keeps no typed key: its Models page says the key is managed by the operator). `x-ai-up/u0111/model-egress-0111.json` sha256 `20307c779fcb6580400b32f6033c279cdef1119bebc4afd11a4903c5c5ea1250`
- After the upgrade the reminder, the agent (with exactly its tools, section 5), the folder place and the model row are kept. The reminder 0.1.11 had misparsed as 09:00 UTC is kept with an honest note: "An earlier version of the app set this as 09:00 UTC. If you meant that hour on your own clock, mark it done and set it again." `x-ai-up/shots/u12-today.txt` sha256 `94baeeb5225995d9bf236892bc23f6c258bba51135b45347948c700b8a63c0c4`; `x-ai-up/shots/u14-agents.txt` sha256 `e8a0e7276637b199b2e9dbc055b393d1ca8aa03f32b9e3ad50837615a49488ff`; `x-ai-up/shots/u15-folders.txt` sha256 `7a36142047df01ee53ca264f31de8192079d1df6feebdcfb873d0333f0378784`; `x-ai-up/shots/u16-models.txt` sha256 `88ab809a982f0a73535eaeed037dbf1e930e7413d883c9d29f099478dd6415ab`
- Quiet hours show '—' after the upgrade: 0.1.11 keeps them only in its page's storage, and the 0.1.11 app had itself been restarted (with the variable) before the upgrade, which already loses them (new port, new origin). Not a 0.1.12 loss; 0.1.12 keeps them across restarts (above). `x-ai-up/shots/u13-notif.txt` sha256 `06d69dcd3f55447493f8602d3cf7c1dc09fef007a443dd1257be7cb496bb4ec3`
- The model statuses after the upgrade (U2, U1, UK, U3, U-R) are in the B8-01 table: true in each state; the kept key answers after unlocking with no re-entry.

## 5. Authority (both directions)

Agent: `qa-agent`, connected on the browser Agents page with apps.use, apps.install and apps.records.write; calls go through the app's own rails-mcp helper (the copy the app places in its state folder, `~/.local/state/io.redevops.agentic-apps/authority/agents/bin/rails-mcp`) with `common/mcp_call.py`, which reads the token file itself.

- Tool list matches the grants exactly: apps_list, apps_get, apps_state_add, apps_state_update, apps_request_install, apps_request_status (no apps_state_list, which needs apps.records.read). `x-ai/m-list-qa-agent.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`
- Proposal held for a person: `apps_request_install` returned state pending with an approval link; the review says "What approving does: Installs this definition for the tenant local. It gives no agent any permission and changes nothing in any other application." and "An agent needs these permissions to use it (installing grants none)"; Approve gave "Done and verified — Verified by reading it back yes — Record qa-visit-notes@1". `x-ai/m-propose.json` sha256 `99a701b638c96fbddc2fb738da2a915a4f0f63ce91ccbf277313853c05850598`; `x-ai/shots/au2-review.txt` sha256 `e5669cd01349e284792ce679438f771d3ee9e5887fc787c4bcd9cb5d754aff48`; `x-ai/shots/au3-approved.txt` sha256 `12faac968a9bf461889e3908b9cd854d51fc83610cc635ae3002f82f3f544462`
- Inside a grant, no prompt: `apps_state_add` (apps.records.write) saved the record at once (revision 1); the application page shows "Visit on Monday at 10:00 qa-agent". `x-ai/m-state-add.json` sha256 `d9f75002c68453d38df9d7794e5dd70619d753948f9181c7709ab520b7da7925`; `x-ai/shots/au6-visit-notes.txt` sha256 `55088280b6ea5927c1d7cbde71e977aea22101029a8224a5513aa1f983fde37a`
- Outside a grant, refused: `apps_state_list` returns 'unknown tool "apps_state_list": this agent is not offered that capability'. `x-ai/m-state-list-denied.json` sha256 `4d1c56ba2c61d14c44ff4cf11c147056fac15a5e65c37cb7b46cf64716951a61`
- The agent created in 0.1.11 is offered exactly its granted tools after the upgrade. `x-ai-up/m-list-agent-0a710231bb97.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`
- Activity still says "Nothing has happened here yet" after the approval and the write (L-16). `x-ai/shots/au9-activity.txt` sha256 `e0c0f8f8f6b9b7df4b576332122ad47b711da574773016c58f6fff10d2da5362`

## 6. Interactive UI (v0.5.27) on the desktop edition

The interactive-view renderer ships in the served bundle (section 7), but on the desktop edition no path opens an interactive view: views come from a products registry (`AGENTIC_OS_PRODUCTS`), the desktop sidecar does not set one (its environment carries only `AGENTIC_OS_HANDOFF` among the app's variables), and with a valid session `/api/products` and `/api/products/interactive/…` answer 404. Per the known list this is not a finding, and these are not desktop features.

| Check | Result |
|---|---|
| Open an interactive view from Sidekick; scoped questions about a step, an assertion or selected evidence | not exercisable: no view source on the desktop edition |
| Persistence of views across restarts | not exercisable; native state persistence passes (section 4) |
| Navigation to evidence | native route: 0 clicks: the quoted lines show under the citation '[1] plan.txt:1-3' ('Show the passage' is open by default; one click folds it) |
| Layouts and accessibility | browser layouts pass (section 4); the launcher keyboard pass was run on arm64 (needs tauri-driver); no automated accessibility checker |
| Authority inside views | not exercisable; the app's authority paths behave correctly in both directions (section 5) |

## 7. Packaging matrix (from the installed bytes)

The frozen sidecar archive was read with PyInstaller's own archive reader on the controlling machine; served files were fetched from the running app; routes were fetched in the signed-in page.

| Component or capability | Status | Evidence |
|---|---|---|
| Projects UI bundle v0.5.27+12d43f51 | shipped | frozen `agentic_os/projects_ui/`: `assets/index-BFJulWVC.js` `0097f5e7c89bcb63740f1bc4ac82189b8e7ed04e391223f4f47277a880f49a9c` (613474 bytes), `assets/index-COFW0FN6.css` `4d682649…`, `assets/mockDashboards-*.js` `6959df5e…`, `index.html` `069f2c3b…`, `.pinned-sha256` `e7595bb9…`, equal on all four Linux installers; the running app serves the same JS (`x-ai/pm-served-assets.txt` sha256 `c8278cb4088dadf474c5595d67c9c453a5dbf99a587b38797800cfa000348ba9`); About pin `v0.5.27+12d43f51` |
| Interactive components in the served bundle | shipped (inert) | the app chunk contains `aos.interactive-view/v1` (2), `/api/products/interactive/` (1), `interactive_view` (10) |
| Interactive-view endpoints (`agentic_os.products.routes`, `agentic_os.products.interactive`) | present, not mounted | mounted by `agentic_os.projects_api` only with a products registry, which the desktop sidecar does not set; `/api/products*` answer 404 with a session (`x-ai/pm-routes-session.txt` sha256 `c45a74488829371fb25b3a7356b9a1cdba42a739aad4178cc781a3fa13d623f2`; `x-ai/pm-sidecar-env-names.txt` sha256 `a2503d8d12e9bee158e76fbd15ee7db2fddd88720ebd5265bae8d032f0cb7b0e`) |
| Scoped Sidekick review turns (`review_turns`) | present, not mounted | served only under the products routes |
| Durable investigations / Mission discovery (`agentic_os.mission.api`, `sentinel_ids`; `mission.security_timeline`) | in the archive, not served on the desktop | `/missions*` are not app routes (401 at the session gate) |
| App definition capabilities (`app_definition_capabilities`) | shipped | used by the Applications approvals (section 5) |
| UI data source | sample | `/api/ui-config` reports `data_source` `sample` (`x-ai/pm-ui-config.txt` sha256 `e4521944b354beb7dacf960cba7e76575f6bff03c5f09f38f26181fa2bdacff5`) |
| Edition boundaries | kept | no server-only route is served on the desktop |

## 8. Findings

No Blocker and no Major.

| ID | Severity | Status | Finding | Evidence |
|---|---|---|---|---|
| L-3 | minor | open | Source health shows times in raw UTC ISO-8601 (for example '2026-12-31T23:39:53+00:00'), not the user's zone | x-ai/shots/h3-sources-health.txt sha256 253b3940a4ddb3623a591b442b3f885e403b36a69cc3caa3e25d482d0163dec0 |
| L-4 | minor | open | Removing the app leaves all user data, agent token files and the keyring item, and nothing in the app says so (the Retention text says they are deleted with the app's data) | x-ai/d-purge.txt sha256 7aec562bd0d4d15daeaa26130b4241f72940006dd962b19b2e704f3c4489ffbc |
| L-7 | cosmetic | open | A refused key (HTTP 401) is still framed as 'The address did not answer like a model server: The server refused the key (HTTP 401). Check the key.' | x-ai/shots/e1-wrong-key.txt sha256 55c5b8d506538223f2843378767573aeb29cfac3b3d2ffd489edea066b8bda99 |
| L-8 | cosmetic | open | Search box shows the macOS shortcut hint (⌘K) on Linux | x-ai/shots/S1-00-today.txt sha256 858200cf9634d80d356774f9ed29d61fba1ad98061474a485bcd1d4f72601b84 |
| L-9 | cosmetic | open | 'N of 4 left' (for example '4 of 4 left', '2 of 4 left') above five numbered setup steps | x-ai/shots/S1-00-today.txt sha256 858200cf9634d80d356774f9ed29d61fba1ad98061474a485bcd1d4f72601b84 |
| L-10 | cosmetic | open | Launcher line 'Release, release line r0-prime.' | x-ai/shots/c00-L3-check-launcher.png sha256 5147e2124c45ff8f25b9883c7ad75e2c04cc4275fce7fd47097033553ad63043 |
| L-12 | cosmetic | open | Other product names: keyring item 'rAIls Apps credential store key', launcher check header 'ReDevOps — device readiness' | x-ai/shots/c00-L3-check-launcher.png sha256 5147e2124c45ff8f25b9883c7ad75e2c04cc4275fce7fd47097033553ad63043<br>x-ai/d-purge.txt sha256 7aec562bd0d4d15daeaa26130b4241f72940006dd962b19b2e704f3c4489ffbc |
| L-13 | minor | open | After the app quits, its open page shows contradictory banners: 'This page keeps trying and refreshes by itself when the app answers again' and 'this page cannot reconnect on its own' (as DMG MI-2) | x-ai/shots/c1-after-close.txt sha256 6475de3280496ad9065421f007bb7900d28032460867b72fd06346b396e25567 |
| L-15 | minor | open | The AppImage needs the host's libEGL (libegl1, present on a stock Ubuntu desktop) and, without it, exits silently when started from the file manager: no window and no message (run in a terminal it stops with exit code 127, 'error while loading shared libraries: libEGL.so.1') | x-ai/l15-no-libegl.txt sha256 56a31491a736a90655cd70a91976db3059546f5a592576ff9dc0893c475b196a |
| L-16 | minor | open | Activity says 'Nothing has happened here yet. Missions, approvals and connected apps record what they do here.' after an approved install ('Done and verified') and an agent's record write; the approval and the record are shown truthfully on Approvals and on the application's page (also so at 20c9a0cf, not reported then) | x-ai/shots/au9-activity.txt sha256 e0c0f8f8f6b9b7df4b576332122ad47b711da574773016c58f6fff10d2da5362<br>x-ai/shots/au3-approved.txt sha256 12faac968a9bf461889e3908b9cd854d51fc83610cc635ae3002f82f3f544462<br>x-ai/shots/au6-visit-notes.txt sha256 55088280b6ea5927c1d7cbde71e977aea22101029a8224a5513aa1f983fde37a |

L-15 is classed Minor: libegl1 is present on every stock Ubuntu desktop, so a normal user does not meet it, but where it is missing the app gives no sign at all. L-11 and L-14 are launcher views not reachable without tauri-driver here; they are recorded on the arm64 installers.

## 9. Harness defects

Not counted as findings.

| ID | What | Handling |
|---|---|---|
| H-1 | the amd64 base has no tauri-driver / WebKitWebDriver, so the launcher could not be driven by its element ids | launcher started by running the AppImage file and pressed with the mouse, read from screenshots; launcher-only checks cited from arm64 |
| H-2 | the 0.1.11 GA app takes no typed key on Linux, and its file:// launch page cannot be opened by snap Firefox | variable-named key; a copy of the launch page opened and deleted |
| H-3 | the B8-01 steps were run four times before FD-a was valid. Run 1: the mouse pressed Start & open before the emulated AppImage's page had drawn, so in S3a, S8b, F1 and the FD-a setup the app was not running (no prompt, blank web status). Run 2: no browser was open (the state wipe closes Firefox, and the emulated snap Firefox needs about 3 minutes to open its control port), so every web step timed out. Run 3 (valid up to F1): the FD-a setup's press again came before the page had drawn. Run 4: a control session left by a browser step stopped by the auditor held Firefox's control port, so the FD-a setup could not reach the page. In runs 1, 3 and 4 the FD-a deletion was refused by fdrm.py's own id check (the row id was empty): nothing was deleted | each failed run's files kept in x-ai/attempt1/, attempt2/, attempt3-fda/ and attempt4-fda/ (run 3's A-S2 to A-F1 files are the ones cited); app state wiped between runs 1 and 2 inside the guest; Firefox started on its own and its control port awaited; the leftover driver stopped by pid; the press now waits until the launcher's page shows text (ua29/pagewait.sh) and the launcher is closed by its own process id (ua29/closeapp.sh); FD-a, the journeys and the removal were then run again |
| H-4 | l15.sh's screenshot of the desktop without libEGL was not saved (the shots folder did not exist yet) | L-15 rests on the process and window counts and the terminal run's exit code and message in l15-no-libegl.txt; l15.sh now creates the folder |
| H-5 | the guest's 9p mount of the harness caches file contents (cache=0x8f), so edits made on the controlling machine to a script the guest had already read were not seen in the guest: run 3 of the B8-01 steps executed xai-b8.sh as first written (no extra wait before the press, the launcher closed by window title) although the copy on the controlling machine had been changed | run 3's A-S2 to A-F1 results stand on their own evidence (each step's prompt screenshot, web status, launcher screenshot and stand-in request delta); the guest's page cache was dropped and every harness and step file was compared by sha256 between guest and controlling machine (all equal) before the FD-a rerun |
| H-6 | the upgrade pass's last step (the 0.1.11 agent's tool list) named the deb's helper path /usr/bin/rails-mcp, which an AppImage does not install, so it failed to start the helper | rerun at once on the same running app with the AppImage's own helper copy in the state folder (sha256 bb734f37…, the 0.1.12 rails-mcp); its output is m-list-agent-*.txt |
| H-7 | the x-ai agent's token file was deleted by the state wipe before the upgrade pass, so the evidence index could not be given it as a secret file | the evidence of both passes scanned for token-shaped strings with a pattern self-tested on the live token file: 0 found |

## 10. Not covered

- Interactive views: not exercisable on the desktop edition (section 6).
- Launcher-only checks that need its element ids (tauri-driver, absent on the amd64 base): the launcher's keyboard pass, WX-2 (AI agents › Connect) and so the launcher agent's MCP checks, the About / Legal view, and the no-session-bus case were run on the arm64 installers (same launcher source); the launcher's Model view and Check this device were read from screenshots here.
- FD-b, FD-c, KM, CTL and S6a/S6b: run on the arm64 deb (same code).
- Automated accessibility checking; real hosted providers; Wayland / GNOME Shell; native x86_64 hardware and GPU (the VM is emulated, software rendering).
- The snap packages: outside this audit's scope.

