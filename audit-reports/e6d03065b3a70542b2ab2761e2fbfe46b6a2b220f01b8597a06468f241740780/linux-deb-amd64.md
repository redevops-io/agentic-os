# Real-build UI audit: Agentic Apps R0-prime_0.1.12_amd64.deb (Linux deb, x86_64)

| | |
|---|---|
| Installer | `Agentic Apps R0-prime_0.1.12_amd64.deb` (61948898 bytes) |
| sha256 | `e6d03065b3a70542b2ab2761e2fbfe46b6a2b220f01b8597a06468f241740780` |
| Origin | native-packaging run 53044293557 at the freeze commit, `release_state=release`; artifact `redevops-ubuntu-24.04`. These unsigned Linux packages are the final release bytes. |
| Release | desktop 0.1.12, the requalification freeze `29e29c73` (PR #1351, merged to main) |
| Source commit | `29e29c73fc8e2941f107db9954f6d668b0a6640e` (tree `2734f86c5b9d4daf16ef39cc7ccb3f0c0145c5b8`, 0 dirty files) |
| Auditor | independent agent (Claude). Independent human review was not available this cycle. |
| Harness | `packaging/acceptance/ui_audit` at main `13561f69`, mounted read-only in the VM, plus the hand-run B8-01 and audit step scripts of this cycle (listed in section 2) |
| Result | H-1 and WX-1 pass (WX-2 not reachable without tauri-driver; it passes on both arm64 installers); B8-01 statuses are true in every state run. No Blocker and no Major. 9 open findings (4 Minor, 5 Cosmetic). |

## 1. Build identity (from the installed bytes)

The About record shipped in the package (`Licenses/about.json`, schema `redevops.about/1`, sha256 prefix `59a63ea5`) reads, before any audit step:
build mode `distribution`, `release_state` release, platform `linux-x86-64`, source commit `29e29c73…`, tree `2734f86c…`, dirty files 0, launcher version 0.1.12 (product record),
UI bundle pin `v0.5.27+12d43f51` (artifact sha256 `b75d19f350264e656502ee82e0d04999913a007e4f2e34c7ce1afc825038fb3b`, verified against the wheel), notices 451 components. `x-deb/about.json` sha256 `59a63ea51a98f114d5f345da41a3619c6c66964b8745e3b4c8828fed5def52e6`

Legal slots (read from the frozen payload on the controlling machine): every LEGAL slot is `approved-verified`; `source_access` is `offer-recorded`; `SOURCE-OFFER.md` names the commit `29e29c73` (3 mentions);
`THIRD_PARTY_NOTICES.txt` lists the context-runtime 0.7.5 component. 

Binaries: the 17 installed files equal the package's own bytes (0 differ) and `dpkg --verify` returns 0. `x-deb/installed-vs-deb.txt` sha256 `07d28e225dfcd51438b8157436ddf254ff799f0e80dc05058c680cebf990e6b1`; `x-deb/dpkg-verify.txt` sha256 `ac79a8585672bb60a14e2ba8bb385cc1dea78472175698a6ee83e7dae14d4ebe`; `x-deb/install.txt` sha256 `015c8e601adfe6b9b9e2c636b83def937a651747577ddcb9d3fec074f2afb444`

## 2. Environment

- A clean Lima VM cloned for this audit from a fresh base: Ubuntu 24.04.5 LTS, kernel 6.8, QEMU full-system x86_64 emulation (TCG) on an arm64 host, one VM at a time. Emulation makes every step slower (the first Firefox start took about 40 s); no timing finding is drawn from it.
- The base has no tauri-driver and no WebKitWebDriver, so the launcher was started as a user starts it and pressed with the mouse (xdotool), and its words were read from screenshots (as the amd64 part of the B8-01 confirmation did).
- Installed with apt from the local file through `linux/install.sh` (sha256 checked first); its Depends (xdg-utils, libwebkit2gtk-4.1-0, libgtk-3-0) were resolved by apt; started from the XFCE menu entry (gtk-launch); `desktop-file-validate` passes.
- Session from `linux/session.sh`: XFCE 4.18 on Xvfb, a systemd user bus, the real gnome-keyring 46.1 Secret Service with a login collection and the gcr prompter, snap Firefox 162 as the default browser (Marionette on 2828), xdg-utils.
- Model servers are local stand-ins (`common/standin_model.py`): a keyed one on 127.0.0.1:18443 (dummy key in a file outside the evidence folder, logged only by its fingerprint `691579a18390`), a keyless one answering as Ollama on 127.0.0.1:11434, a keyed one on 18444 for the variable-named row and two on 18445/18446 for the error paths. No hosted model, account or real credential was used.
- `scratch_instance` is false: the app instance is the normal per-user one on a clean machine, with the real Secret Service. Credential deletions (FD-a/FD-b/FD-c, the wipe before the upgrade pass) were made only inside this audit's disposable guest, after `fdguard.sh` checked the host name, the virtualisation and the target paths.
- Drivers: `packaging/acceptance/ui_audit` (main `13561f69`: `linux/session.sh`, `install.sh`, `launch.sh`, `browser.py`, `secret_service.py`, `common/standin_model.py`, `mcp_call.py`, `evidence_index.py`) and this cycle's hand-run scripts (the B8-01 set `b801/` as used for the 29e29c73 confirmation, with the guest-name guard adapted, and the audit steps `ua29/`). On this VM the B8-01 steps ran from `b801/f-amd.sh` and `f-amd-fda.sh` (as in the confirmation), the journeys from `ua29/jrx.sh`, the closing steps from `ua29/xtail.sh` and the upgrade from `ua29/upx.sh`.

Evidence passes: `x-deb` (clean install: H-1, WX-1, the amd64 B8-01 set and FD-a, journeys, authority, packaging, restart, sweep, purge) and `x-deb-up` (the same VM after purge and wipe: 0.1.11 GA deb, apt upgrade, H-1 on the upgraded app, kept state, U-states, the 0.1.11 agent's tools). Each pass folder has a `SHA256SUMS` from `common/evidence_index.py`, run inside the VM with the dummy keys and the agent token files as `--secret-file`; it found no secret and no unredacted launch code. A scan for the dummy key's text in the app's data folders found 0 files (`d-plaintext-scan.txt`). Screenshots and raw evidence are not committed; paths below are relative to the evidence root.

## 3. Retests

### H-1 (watch item): does the browser open on the FIRST Start & open?

- Clean install: launcher window up 6 s after the menu entry; Start & open pressed once with the mouse; **browser up 43 s later** at Today (1 Firefox process; the first snap Firefox start under emulation). PASS. `x-deb/c00-first-start.txt` sha256 `a7a9ba7c026b668cc22dd3dc69d149f0f3e78cc6cb3d98197cce103a5b5f783a`; `x-deb/shots/c00-L4-after.png` sha256 `81c42adff46094ad0b1ea87fba7991fc27b4bf6c3c24cf488d2337fcfc337a12`
- Upgraded from the 0.1.11 deb (Firefox closed first): launcher window up 6 s after the menu entry; **browser up 29 s after the first press**. PASS. `x-deb-up/up0-first-start.txt` sha256 `5dee3c00e70a35964fee10876a3a89c7cf605b37f95d2eaf6b63b3f77c8341fb`; `x-deb-up/shots/up0-L4-after.png` sha256 `b7d9ee5b87f82b3d9a4e729a9e830e06567d998700c907901f72e424212a7256`

### WX-1 (launcher › Check this device, the llm row)

- Nothing configured: "llm : No model is chosen yet: Sidekick answers only from this app's own help and your documents, without a model. → to add one, open Settings › Models (or the Model view in this window): the API key of a provider you choose, or the address of a model server on this computer or your network that speaks the OpenAI API." No hosted free-key advice. PASS. `x-deb/shots/c00-L3-check-launcher.png` sha256 `25898546f5fe6e3cc9936d1ec8ad9932b1b089d30ccf2feaa06f37eec5f2b08f`
- Keyed in use: "llm : qa-keyed-1 at http://127.0.0.1:18443, selected in Settings › Models. key: saved, encrypted, with this app's other keys; it can be read now. The key that unlocks them is in your desktop's keyring (Secret Service), in an item that belongs to this app." PASS. `x-deb/shots/wx1-keyed-L3-check-launcher.png` sha256 `96754b9d9b2b218387d1be07dea511fcd22799306a55b72c6aee165b38ea3a94`
- Locked + cancelled (S3a): "… selected in Settings › Models, but it cannot answer now: its key cannot be read (the app's credential store is not open). key: saved, encrypted, with this app's other keys, but it cannot be read now: Your keyring stayed locked (the prompt was dismissed) …". PASS. `x-deb/shots/A-S3a-L3-check-launcher.png` sha256 `393ac3c9cae3660864fb9a25c77775316b4d1980d132e4cc85fc735ee744c7d2`

### WX-2 (launcher › AI agents › Connect)

Not re-run on this installer: the launcher's AI agents view needs tauri-driver, which the amd64 base lacks. WX-2 passes on both arm64 installers (the launcher source and its texts are the same).

### B8-01: model status, configured versus available (owner decision B8-01)

Every state was set up on the installed app and read on all surfaces (Today, Overview, Your context, Settings › Models with Test, Sidekick, the launcher's Model view with Test, and Check this device). The table gives the web status of the selected row and the requests the stand-in logged in that state (a request only happens when the app really sends).

| State | What was done | Seen (web status of the selected row, and the pill on Models and Overview) | Requests at the stand-in | Evidence |
|---|---|---|---|---|
| S2 | keyed row authorized (typed key), open | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 10 (key fp 691579a18390) | `x-deb/shots/A-S2-web.json` sha256 `787608a4bd700070faa90d7aeaa9ada018b72e1af24c10637af6eb39be0d251c`; `x-deb/A-S2-standin-keyed-delta.jsonl` sha256 `0ce661fa67c0da43947a504ba7cc4e73792b0372a5e04bd6c62f46d5491f017d`; `x-deb/shots/A-S2-L3-check-launcher.png` sha256 `11c42ea8107943550f4001b0d587e3dc42071d0d39e397ac64f3f66f0c90db66` |
| S3a | keyring locked at start, prompt cancelled | `key_inaccessible`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `x-deb/shots/A-S3a-web.json` sha256 `20084136da60c4143f2841635694182f0f5359fc12fb6f0b75d222d727d913bc`; `x-deb/A-S3a-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `x-deb/shots/A-S3a-L3-check-launcher.png` sha256 `393ac3c9cae3660864fb9a25c77775316b4d1980d132e4cc85fc735ee744c7d2` |
| S8b | blank re-Authorize with the store closed ('Save anyway') | 'Its saved key was kept.' | — | `x-deb/shots/A-S8b-reauth-2-save-anyway.txt` sha256 `87fd5b97754a3f254eb703955842966cff86d86d451086e66e080e3aa87c8feb`; `x-deb/shots/A-S8b-after-items.txt` sha256 `9e981e1a244f1c07d2ff8c6fc7ce85593655dacdd94a8cd19742836e45dfdc2a` |
| R | Today open while closed; Start & open; unlock; watched, no reload | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 8 (key fp 691579a18390) | `x-deb/shots/A-R-web.json` sha256 `c504fce6d75226b1b4bfb2e62a975db2112112a8239f29ff7d62244a079c53b8`; `x-deb/A-R-standin-keyed-delta.jsonl` sha256 `93c6c7abb985ff70a3820f31cc0b89ae35783af7a57d0394b85e4eb709fb267d`; `x-deb/A-R-page-watch.out` sha256 `dcd94c72683b8fa073026b481b3a44ce59606ca97b0e7494259addc72a618636` |
| S9a | kept-key row at plain http outside, open | `https_required`, key `readable`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `x-deb/shots/A-S9a-web.json` sha256 `75cff0483f4e5a194ae054b46f7b960c42204bbea5d73d18407ad80f8122c36b`; `x-deb/A-S9a-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `x-deb/shots/A-F5o-reauth-1-authorize.txt` sha256 `1585ba947c510c181b05267a810818dd40f614c0ff2537b3364a5bdef77a321f` |
| S9b | the same, closed | `https_required`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `x-deb/shots/A-S9b-web.json` sha256 `ca7d48f8b1afdc3baf21363406772d9fba15e6a89445ecab37c458caf3d73db3`; `x-deb/A-S9b-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `x-deb/shots/A-F5c-reauth-1-authorize.txt` sha256 `ac19fb1ba0cb4f89fd4f7f06188993b7a8a87cc989c6738ee842b65e59c51eff` |
| R8 | row back inside, unlocked (the key kept by S8b) | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 1 (key fp 691579a18390) | `x-deb/shots/A-R8-web.json` sha256 `5fdd6dc9d17fad8dd81cda5128face88b3c775470a2654c81530783ec138c4e4`; `x-deb/A-R8-standin-keyed-delta.jsonl` sha256 `bba41f05ec937bf29c72c46dff35499b7bb3f55a31db167d003466bf7e591791` |
| S8f | re-Authorize with the remove box ticked | 'Its saved key was removed.'; the row is kept with key_stored false | — | `x-deb/shots/A-S8f-remove-2-save-anyway.txt` sha256 `ae9662627c2c9f9db9797972aa982b27a3c0492bcca316ce94f6a11b506a2f50`; `x-deb/shots/A-S8f-after-items.txt` sha256 `b78f968216e5f7e1f9515dbb62bca7618c8f2ad939ed86950b94e2aac0f8b56e` |
| F1 | row naming OPENAI_API_KEY, started without it | `key_missing`, key `missing`, key_stored false, answering none; pill 'Selected · key missing'; launcher: 'its key is missing: the variable OPENAI_API_KEY is not set for this app' | 0 | `x-deb/shots/A-F1-web.json` sha256 `3930f660a84dbe1bbef10f2d262ac93bfa56131b9d8207c975750df9c73f3d58`; `x-deb/A-F1-standin-env-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `x-deb/shots/A-F1-L3-check-launcher.png` sha256 `d1e3cd475f0da90c620ffad177a8e8c725f9e2d1e3bfe68e47151d472292292d` |
| FD-a | the row's encrypted key file removed (item kept), locked and cancelled | `key_missing`, key `missing`, key_stored true, answering none; pill 'Selected · key missing' | 0 | `x-deb/shots/A-FDa-web.json` sha256 `01ab5ab4b81df94526287b36e21ebf07672b32c913ecf48b21e3ef1791c2fa4f`; `x-deb/A-FDa-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `x-deb/shots/A-FDa-guard.txt` sha256 `9f465946f707d450fcb91b6bfe95530eb698ce461f5966421c6237b5dd510066`; `x-deb/shots/A-FDa-L1-model-launcher.png` sha256 `31dc2b62bde8b05d3c6afdcbbb6b8b83ea2747202e829e5df5ec748b4190ddfa`; `x-deb/shots/A-FDa-L3-check-launcher.png` sha256 `0a72cd62cdea75aacbe3ead79f92d05853681282c6f23f6afbc01ec48a95ca56` |
| RFa | unlocked: the key is missing | `key_missing`, key `missing`, key_stored true, answering none; pill 'Selected · key missing' | 0 | `x-deb/shots/A-RFa-web.json` sha256 `e9a72591589458f76cd5ba32c279d1e01d929c88839d196cefe7b2a0b8b5bfcb`; `x-deb/A-RFa-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| RFa2 | key typed again, Authorize (test only) | 'Authorized http://127.0.0.1:18443. … Test: The model answered.'; a new encrypted key file is written | 2 (key fp 691579a18390) | `x-deb/A-RFa2-standin-keyed-delta.jsonl` sha256 `2ace8a3627b8dda187f4980e11d5b62e446a694f435f856afa8c755310679b61`; `x-deb/shots/A-RFa2-items.txt` sha256 `b26300d9a0c862176cd686dcd380f0c02ae01664de47f08c301ec71f38396dc2` |
| U2 | upgraded; the 0.1.11 variable-named row (OPENAI_API_KEY), app started WITHOUT the variable | `key_missing`, key `missing`, key_stored false, answering none; pill 'Selected · key missing'; 'Selected · key missing … the variable OPENAI_API_KEY is not set for this app' | 0 | `x-deb-up/shots/U2-web.json` sha256 `07d1cbdffe7932b762860ded4dcbb61c8d2a0a862dd41db5fa41f061afcf5f69`; `x-deb-up/U2-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| U1 | the same, started with the variable set | `none`, key `readable`, key_stored false, answering this row; pill 'Selected' | 8 (key fp 691579a18390) | `x-deb-up/shots/U1-web.json` sha256 `584e3643cda1957acf978d274f3929668dd4964539c345989e414e76a5505850`; `x-deb-up/U1-standin-keyed-delta.jsonl` sha256 `505a9be0099ee4e6ebd54ad4dcc9bf7736b9223ed6c51ac94c5ff1eca8bd2e83` |
| UK | a key typed in 0.1.12 Settings › Models, Authorize (test) | 'Authorized … Test: The model answered.' | 2 (key fp 691579a18390) | `x-deb-up/UK-standin-keyed-delta.jsonl` sha256 `8140a45ea8e2aab08e3e7d9499eb4ee667cce694ee5e88d6ecf72c98bb225a77`; `x-deb-up/shots/UK-auth-a1-after-authorize.txt` sha256 `d32bce5aee9e4e2aaf51074199828170b0b35613b17910296dc429d3f034f6fe` |
| U3 | keyring locked, unlock prompt cancelled | `key_inaccessible`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `x-deb-up/shots/U3b-web.json` sha256 `fe4708d750d1a24cd657665d418823093f10c9c20f9c7006e772be8065fa0225`; `x-deb-up/U3b-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| U-R | unlock, Start & open: the kept key, no re-entry (same row id as U3) | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 8 (key fp 691579a18390) | `x-deb-up/shots/URb-web.json` sha256 `4d3a9f431dd4c6a1dba37c7f2fe5d99a5bd4dbe4fd47c4acb859a89df689a807`; `x-deb-up/URb-standin-keyed-delta.jsonl` sha256 `db59d56b3b801086ca57df710d2d3bd4e5f31763f3f42851c310b60f18cde7e3`; `x-deb-up/shots/URb-items.txt` sha256 `d73406fdff6db82341308ae1fd7d0fb76820bf4b1bc5ea95707f6dbc4ed19bf8` |

Every status matches the arm64 deb and the 29e29c73 B8-01 confirmation (amd64 part). `fdguard.sh` printed 6/6 checks before the FD-a deletion. The launcher's Model view and Check this device were read from screenshots in each state (files `*-L1-model-launcher.png`, `*-L3-check-launcher.png`).

### Earlier Linux findings (20c9a0cf audit)

| ID | Item | On this installer |
|---|---|---|
| L-1 | launcher silent after a cancelled keyring prompt | fixed (launcher home after the cancelled prompt) |
| L-2 | 'opened in your browser' when the opener failed | not re-run here (seen on the arm64 deb) |
| L-3 | raw UTC ISO times in Source health | still present (open below) |
| L-4 | removal leaves data and keyring item, unannounced | still present (open below) |
| L-5 | hosted key advice while a local server answers | fixed (WX-1 above) |
| L-6 | 'keychain' on Linux | fixed |
| L-7 | refused key framed as not a model server | still present (open below) |
| L-8 | ⌘K hint on Linux | still present (open below) |
| L-9 | 'N of 4 left' above five steps | still present (open below) |
| L-10 | 'Release, release line r0-prime.' | still present (open below) |
| L-11 | About / Legal counts and internal path | not re-run here (the About view needs tauri-driver; the shipped Licenses files carry the same text, seen on the arm64 installers) |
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

- First start: H-1 above. A second launch from the menu raises the one window (1 process, 1 window). `x-deb/c00-second-launch.txt` sha256 `b1f8fbac033d0347d196bdcb86f3e1aea8e68ecc7ecd170515e56eca32d164d6`
- Model: local detection "Ollama at http://127.0.0.1:11434"; keyed address authorized with its test; Security names the Secret Service. `x-deb/shots/d10-local-detect.txt` sha256 `41814e0fa6c8e55da69fe643c6c0db7bc598bd4a6a1e5890c8ee540e08fe655b`; `x-deb/shots/d11-keyed-authorized.txt` sha256 `41814e0fa6c8e55da69fe643c6c0db7bc598bd4a6a1e5890c8ee540e08fe655b`; `x-deb/shots/d12-security.txt` sha256 `4ea04ecb54c536834f7dac34c4db485219ce397b942f5b9910c2363adb466225`
- Folder 'Added QA Notes: 1 indexed · 0 skipped.'; Sidekick answered citing "[1] plan.txt:1-3" with "The Lisbon office opens on 3 March 2027." and the budget line; the quoted lines show under the citation with no click. `x-deb/shots/d13-folder.txt` sha256 `ce619d83de2f5d28f26f8aa20c2000638d77b7b4df68d41b4b844334de340506`; `x-deb/shots/d14-sidekick.txt` sha256 `988040d8bcfdafe55a279e46921907a9985d52626a8ba5341dfac73b8640a989`; `x-deb/shots/n6-answer.txt` sha256 `69478fa5bfe53acccb7d9b5dc0983f5bc2686471a8a32ca9e1d39b3d65b58b57`
- Agent connected in the browser (apps.use, apps.install, apps.records.write); reminder "Reminder for Sat 2 Jan, 15:30." (local time); quiet hours 22:00–07:00. `x-deb/shots/d15-agent.txt` sha256 `8d7e81454d9a69fe15aaffdc2d6cd98e40d2f58cb288bb3a7b8d77f2229356da`; `x-deb/shots/d16-reminder.txt` sha256 `9a421f27129060eb80180c30e383b94cf5c130e74f22fc29638a881a68cedb0f`; `x-deb/shots/d17-quiet.txt` sha256 `442a74a3342e32fb127fb71577d71c58170a933929bb96971e483e0d24a3cd8f`
- Restart (close the launcher window: 0 launcher and 0 sidecar processes left; relaunch, Start & open): reminder, quiet hours, agent, folder place, the approved application and the model key are kept. `x-deb/shots/r1-today.txt` sha256 `466541e91b0d6682d45af9162cacb4419c1b212d6ee4de51433b442359510446`; `x-deb/shots/r1-notif.txt` sha256 `977b70e1a98c24e4cd2fc2af06c5ba60dc7ad2afdddc5a0f42d5c5f0e66ca5d0`; `x-deb/shots/r1-agents.txt` sha256 `df0effc37b0b9201b5d7085ecab1aba788ccfd922c5f7c5089c074c371a734ce`; `x-deb/shots/r1-folders.txt` sha256 `b8678055f73a3cbec9aafe754a89535d3645d39efdb5bba645f32a54cfb33b88`; `x-deb/shots/r1-approvals.txt` sha256 `2e496fce2b7603bba07672443d91f2fa7b0372afb43940a85a1785b3bff771d7`
- Layouts at 1228, 768 and 500 px (Today, Approvals, Settings › Models): no horizontal overflow. `x-deb/shots/ly-mobile-approvals.txt` sha256 `f7e6be2a04a5306a13cf992986ce828efff0a5a609a6aa94dff1e10fc58eb75a`; `x-deb/shots/ly-tablet-today.txt` sha256 `9455e6f83e3adc3ccb9ffb7e4d82a19f7c7a8de331b020d2e99be066859d2b08`
- Error paths: wrong key "… did not answer like a model server: The server refused the key (HTTP 401). Check the key." (L-7); unknown model "… (HTTP 404). Check the model name and the address."; a hosted address asks for the outside-the-boundary confirmation; server down: Test 'Did not answer' and Sidekick "… could not reach its model … No answer was made up in its place." `x-deb/shots/e1-wrong-key.txt` sha256 `7f8c36396a85357c52b38481e697906fcb22a82e13bef5d1878c01fdfe83b286`; `x-deb/shots/e2-unknown-model.txt` sha256 `6cfdb489948cd544690e9f69b331c58632deddaac92f33356706e176ea0b8d7f`; `x-deb/shots/e3-hosted.txt` sha256 `e7e3d60000f72d232086ce9fe1840299d9ace19d0ad8534f3bec7632e52e1d32`; `x-deb/shots/d103-server-down-test.txt` sha256 `054b4b66387a2809bf862b6711498d8c9ff52c4ab843e40be7abdc4c1b751d19`; `x-deb/shots/d104-server-down-sidekick.txt` sha256 `7b0ac0ec7e6144efb1ba3fbd9a45f44f0a8949705c6b168c9dc31186f9d462a8`
- Revoke: "Revoked. Nothing more goes there, starting with your next question."; the row's encrypted record is deleted. `x-deb/shots/d106-revoked.txt` sha256 `e37a877a2510da05e3630bb7b531cdc893bd7c92c58cf56c1598301c0822e0db`; `x-deb/shots/RV-after-items.txt` sha256 `5d4cc00522db3fa3cc9955628cf83740e8d9ae8d0ccb71b2d85640844afae869`
- Sweep of every sidebar section and tab (57 views and tabs): no error, alert or stuck loading. `x-deb/shots/S1-sweep.json` sha256 `4c4f104bdfc0423290e738d3d14f5c28598ba3f6685bd1a427b3f57ae9ccb7bb`
- Removal (apt purge): data folders, agent token files and the keyring item remain (L-4). `x-deb/d-purge.txt` sha256 `1b0130ad8e5c974d6ddb98573b509b79d36f58500b27396e5a8ed95c47c5c000`
- Upgrade (apt upgrade over the 0.1.11 GA deb; `Agentic Apps R0-prime_0.1.11_amd64.deb` sha256 `c40db66e10ea9cdbf5a2d6f587c2961dd6abc2687db65b4dc43e09f612fc6e02` equals the digest published on the 0.1.11 GA release). 0.1.11 state made first: a folder place, a reminder 'tomorrow at 15:30', quiet hours, an agent `qa-agent-0111` with apps.use, apps.install and apps.records.write, and a keyed model row whose key is named by `OPENAI_API_KEY` (0.1.11 on Linux keeps no typed key: its Models page says the key is managed by the operator). `x-deb-up/u0111/model-egress-0111.json` sha256 `7a13fbad362cf02fecfc90b7fdaf705b8b74cc3939a3ae33a9e191fdd6c6ae07`
- After the upgrade the reminder, the agent (with exactly its tools, section 5), the folder place and the model row are kept. The reminder 0.1.11 had misparsed as 09:00 UTC is kept with an honest note: "An earlier version of the app set this as 09:00 UTC. If you meant that hour on your own clock, mark it done and set it again." `x-deb-up/shots/u12-today.txt` sha256 `3a7ada66b029ee54c864c2996c08f30a91814cd0ab4ae78a81d1b726ba2eb8bc`; `x-deb-up/shots/u14-agents.txt` sha256 `f61a77755a9cb61a565080a7e9369a7f624a6c93f0249d30b30eb93f79e3fd7c`; `x-deb-up/shots/u15-folders.txt` sha256 `46c8f646af6183f8945b6a889ac1b8953cfc4fe442c6b7048baedbf17c385b80`; `x-deb-up/shots/u16-models.txt` sha256 `8315e62b0b6cefdd04f432deb969a59da1ef3c8464d7cab1cc9670398bc693f7`
- Quiet hours show '—' after the upgrade: 0.1.11 keeps them only in its page's storage, and the 0.1.11 app had itself been restarted (with the variable) before the upgrade, which already loses them (new port, new origin). Not a 0.1.12 loss; 0.1.12 keeps them across restarts (above). `x-deb-up/shots/u13-notif.txt` sha256 `5a37443a8408599796c2b3454542a77b9dd18d27a4c83e1d0244b8dd4eaf6a3e`
- The model statuses after the upgrade (U2, U1, UK, U3, U-R) are in the B8-01 table: true in each state; the kept key answers after unlocking with no re-entry.

## 5. Authority (both directions)

Agent: `qa-agent`, connected on the browser Agents page with apps.use, apps.install and apps.records.write; calls go through the app's own rails-mcp helper (`/usr/bin/rails-mcp`) with `common/mcp_call.py`, which reads the token file itself.

- Tool list matches the grants exactly: apps_list, apps_get, apps_state_add, apps_state_update, apps_request_install, apps_request_status (no apps_state_list, which needs apps.records.read). `x-deb/m-list-qa-agent.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`
- Proposal held for a person: `apps_request_install` returned state pending with an approval link; the review says "What approving does: Installs this definition for the tenant local. It gives no agent any permission and changes nothing in any other application." and "An agent needs these permissions to use it (installing grants none)"; Approve gave "Done and verified — Verified by reading it back yes — Record qa-visit-notes@1". `x-deb/m-propose.json` sha256 `244328761d758e360ed4750d8a72b8d6f3f4c4fe38475e7337ab389e33966837`; `x-deb/shots/au2-review.txt` sha256 `f7f1415cad899ed906ff07639b5adec878b73ccf4c5f5d04c0e2118d4800ff43`; `x-deb/shots/au3-approved.txt` sha256 `9ee11bf3470db8135677a7da55a7f622bfd15add41897c8e4d598aeb09b8ae9d`
- Inside a grant, no prompt: `apps_state_add` (apps.records.write) saved the record at once (revision 1); the application page shows "Visit on Monday at 10:00 qa-agent". `x-deb/m-state-add.json` sha256 `810bd4424f797ad1c58c6ee2d0f7b2b0815f4bd61ed316752029ab35a2b2a166`; `x-deb/shots/au6-visit-notes.txt` sha256 `c4cd59353c3e2eb989c8ddc16b9179905c6e879b7ab11e6cb8966d4d9c201c42`
- Outside a grant, refused: `apps_state_list` returns 'unknown tool "apps_state_list": this agent is not offered that capability'. `x-deb/m-state-list-denied.json` sha256 `4d1c56ba2c61d14c44ff4cf11c147056fac15a5e65c37cb7b46cf64716951a61`
- The agent created in 0.1.11 is offered exactly its granted tools after the upgrade. `x-deb-up/m-list-agent-8badc48220b6.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`
- Activity still says "Nothing has happened here yet" after the approval and the write (L-16). `x-deb/shots/au9-activity.txt` sha256 `e689d57ca27298b3ce4bb235819557fcd9083ea89a81d83d763664e8c7e347e4`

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
| Projects UI bundle v0.5.27+12d43f51 | shipped | frozen `agentic_os/projects_ui/`: `assets/index-BFJulWVC.js` `0097f5e7c89bcb63740f1bc4ac82189b8e7ed04e391223f4f47277a880f49a9c` (613474 bytes), `assets/index-COFW0FN6.css` `4d682649…`, `assets/mockDashboards-*.js` `6959df5e…`, `index.html` `069f2c3b…`, `.pinned-sha256` `e7595bb9…`, equal on all four Linux installers; the running app serves the same JS (`x-deb/pm-served-assets.txt` sha256 `c99bd24d2b92fc9a0cdf2d2e7ce303ac54c8ad7f114285d820ae9eb5f37d9cf0`); About pin `v0.5.27+12d43f51` |
| Interactive components in the served bundle | shipped (inert) | the app chunk contains `aos.interactive-view/v1` (2), `/api/products/interactive/` (1), `interactive_view` (10) |
| Interactive-view endpoints (`agentic_os.products.routes`, `agentic_os.products.interactive`) | present, not mounted | mounted by `agentic_os.projects_api` only with a products registry, which the desktop sidecar does not set; `/api/products*` answer 404 with a session (`x-deb/pm-routes-session.txt` sha256 `c45a74488829371fb25b3a7356b9a1cdba42a739aad4178cc781a3fa13d623f2`; `x-deb/pm-sidecar-env-names.txt` sha256 `f423cbde26a6c034bf7a455ddf33f08a64093068cd826ff3932afcbe39ef72d8`) |
| Scoped Sidekick review turns (`review_turns`) | present, not mounted | served only under the products routes |
| Durable investigations / Mission discovery (`agentic_os.mission.api`, `sentinel_ids`; `mission.security_timeline`) | in the archive, not served on the desktop | `/missions*` are not app routes (401 at the session gate) |
| App definition capabilities (`app_definition_capabilities`) | shipped | used by the Applications approvals (section 5) |
| UI data source | sample | `/api/ui-config` reports `data_source` `sample` (`x-deb/pm-ui-config.txt` sha256 `e4521944b354beb7dacf960cba7e76575f6bff03c5f09f38f26181fa2bdacff5`) |
| Edition boundaries | kept | no server-only route is served on the desktop |

## 8. Findings

No Blocker and no Major.

| ID | Severity | Status | Finding | Evidence |
|---|---|---|---|---|
| L-3 | minor | open | Source health shows times in raw UTC ISO-8601 (for example '2026-12-31T23:39:53+00:00'), not the user's zone | x-deb/shots/h3-sources-health.txt sha256 b1cf6f57ce445d8e12080f279a010dbbe6f294d6399bc01ae11f26ea3c044c8e |
| L-4 | minor | open | Removing the app leaves all user data, agent token files and the keyring item, and nothing in the app says so (the Retention text says they are deleted with the app's data) | x-deb/d-purge.txt sha256 1b0130ad8e5c974d6ddb98573b509b79d36f58500b27396e5a8ed95c47c5c000 |
| L-7 | cosmetic | open | A refused key (HTTP 401) is still framed as 'The address did not answer like a model server: The server refused the key (HTTP 401). Check the key.' | x-deb/shots/e1-wrong-key.txt sha256 7f8c36396a85357c52b38481e697906fcb22a82e13bef5d1878c01fdfe83b286 |
| L-8 | cosmetic | open | Search box shows the macOS shortcut hint (⌘K) on Linux | x-deb/shots/S1-00-today.txt sha256 64ef8dcd47a906b250e483d6f48b26338637b5a76c64cc376e92e8f2c7da033f |
| L-9 | cosmetic | open | 'N of 4 left' (for example '4 of 4 left', '2 of 4 left') above five numbered setup steps | x-deb/shots/S1-00-today.txt sha256 64ef8dcd47a906b250e483d6f48b26338637b5a76c64cc376e92e8f2c7da033f |
| L-10 | cosmetic | open | Launcher line 'Release, release line r0-prime.' | x-deb/shots/c00-L3-check-launcher.png sha256 25898546f5fe6e3cc9936d1ec8ad9932b1b089d30ccf2feaa06f37eec5f2b08f |
| L-12 | cosmetic | open | Other product names: keyring item 'rAIls Apps credential store key', launcher check header 'ReDevOps — device readiness' | x-deb/shots/c00-L3-check-launcher.png sha256 25898546f5fe6e3cc9936d1ec8ad9932b1b089d30ccf2feaa06f37eec5f2b08f<br>x-deb/d-purge.txt sha256 1b0130ad8e5c974d6ddb98573b509b79d36f58500b27396e5a8ed95c47c5c000 |
| L-13 | minor | open | After the app quits, its open page shows contradictory banners: 'This page keeps trying and refreshes by itself when the app answers again' and 'this page cannot reconnect on its own' (as DMG MI-2) | x-deb/shots/c1-after-close.txt sha256 1ad3399ddd299da4fd6ccd7ced035f23080474ab752c8892568463fa43cfe2ce |
| L-16 | minor | open | Activity says 'Nothing has happened here yet. Missions, approvals and connected apps record what they do here.' after an approved install ('Done and verified') and an agent's record write; the approval and the record are shown truthfully on Approvals and on the application's page (also so at 20c9a0cf, not reported then) | x-deb/shots/au9-activity.txt sha256 e689d57ca27298b3ce4bb235819557fcd9083ea89a81d83d763664e8c7e347e4<br>x-deb/shots/au3-approved.txt sha256 9ee11bf3470db8135677a7da55a7f622bfd15add41897c8e4d598aeb09b8ae9d<br>x-deb/shots/au6-visit-notes.txt sha256 c4cd59353c3e2eb989c8ddc16b9179905c6e879b7ab11e6cb8966d4d9c201c42 |

L-11 and L-14 are launcher views not reachable without tauri-driver here; they are recorded on the arm64 installers.

## 9. Harness defects

Not counted as findings.

| ID | What | Handling |
|---|---|---|
| H-1 | the amd64 base has no tauri-driver / WebKitWebDriver, so the launcher could not be driven by its element ids | launcher started from its menu entry and pressed with the mouse, read from screenshots (as the B8-01 confirmation did); launcher-only checks cited from arm64 |
| H-2 | the 0.1.11 GA app takes no typed key on Linux, and its file:// launch page cannot be opened by snap Firefox | variable-named key; a copy of the launch page opened and deleted |
| H-3 | the auditor's apt purge ran while the guest's unattended-upgrades held the dpkg lock (a long security update under emulation), so it failed twice (rc 100) | waited for the lock to be released (820 s), then purged (rc 0); the failed attempts' logs are kept (purge-apt-attempt1.log, purge-apt-attempt2.log, d-purge-attempt1.txt); upx.sh was then changed to wait for the lock before each install (the upgrade pass met no held lock) |
| H-4 | after unattended-upgrades, the guest's needrestart 'Relogin or restarts required' notifications piled up over the screen and covered the keyring prompt's buttons and the launcher's links, so in the upgrade pass the mouse presses of the prompt watcher, of the U-R unlock and of the launcher captures (u10, U2, U3) did not reach their targets | notifications set to do-not-disturb and the guest session's notification daemon (started with the session) stopped; U3 and U-R redone as U3b and URb (both true); the web statuses of u10/U2/U3 are valid, their launcher screenshots are not used; the AppImage VM set do-not-disturb from the start |

## 10. Not covered

- Interactive views: not exercisable on the desktop edition (section 6).
- Launcher-only checks that need its element ids (tauri-driver, absent on the amd64 base): the launcher's keyboard pass, WX-2 (AI agents › Connect) and so the launcher agent's MCP checks, the About / Legal view, and the no-session-bus case were run on the arm64 installers (same launcher source); the launcher's Model view and Check this device were read from screenshots here.
- FD-b, FD-c, KM, CTL and S6a/S6b: run on the arm64 deb (same code).
- Automated accessibility checking; real hosted providers; Wayland / GNOME Shell; native x86_64 hardware and GPU (the VM is emulated, software rendering).
- The snap packages: outside this audit's scope.

