# Real-build UI audit: Agentic Apps R0-prime_0.1.12_aarch64.AppImage (Linux AppImage, aarch64)

| | |
|---|---|
| Installer | `Agentic Apps R0-prime_0.1.12_aarch64.AppImage` (129960456 bytes) |
| sha256 | `95ec3d0bb1e7297a96d691eb825df03e1fa5a967267f7a310299a0eef1bf0bcf` |
| Origin | native-packaging run 53044293557 at the freeze commit, `release_state=release`; artifact `redevops-ubuntu-24.04-arm`. These unsigned Linux packages are the final release bytes. |
| Release | desktop 0.1.12, the requalification freeze `29e29c73` (PR #1351, merged to main) |
| Source commit | `29e29c73fc8e2941f107db9954f6d668b0a6640e` (tree `2734f86c5b9d4daf16ef39cc7ccb3f0c0145c5b8`, 0 dirty files) |
| Auditor | independent agent (Claude). Independent human review was not available this cycle. |
| Harness | `packaging/acceptance/ui_audit` at main `13561f69`, mounted read-only in the VM, plus the hand-run B8-01 and audit step scripts of this cycle (listed in section 2) |
| Result | H-1, WX-1 and WX-2 pass; B8-01 statuses are true in every state run. No Blocker and no Major. 11 open findings (5 Minor, 6 Cosmetic). |

## 1. Build identity (from the installed bytes)

The About record shipped in the AppImage (`Licenses/about.json`, schema `redevops.about/1`, sha256 prefix `d2ce1a48`) reads, before any audit step:
build mode `distribution`, `release_state` release, platform `linux-arm64`, source commit `29e29c73…`, tree `2734f86c…`, dirty files 0, launcher version 0.1.12 (product record),
UI bundle pin `v0.5.27+12d43f51` (artifact sha256 `b75d19f350264e656502ee82e0d04999913a007e4f2e34c7ce1afc825038fb3b`, verified against the wheel), notices 451 components. `a-ai/about.json` sha256 `d2ce1a48372976e37cd89c03d657fa4b80175bc5f7479d40a91d2815e8a0719c`

Legal slots (read from the frozen payload on the controlling machine): every LEGAL slot is `approved-verified`; `source_access` is `offer-recorded`; `SOURCE-OFFER.md` names the commit `29e29c73` (3 mentions);
`THIRD_PARTY_NOTICES.txt` lists the context-runtime 0.7.5 component. The AppImage's `Licenses/` folder equals the arm64 deb's file for file.

Binaries in the mounted AppImage: agentic-r0prime `34bf6b4a…`, rails-mcp `a8d152ac…`, redevops-sidecar `3ba8bcd8…` (equal to the controlling machine's extraction of the same file); the rails-mcp copy the app places in its state folder equals the mount's. The AppImage runs on libfuse3 alone (no libfuse2 installed). `a-ai/ai-mount-bin-sha.txt` sha256 `9274a0b1aff7f4c6cddebfce77ea27ee1998e05a3921f074eb18c4a6e4714919`; `a-ai/install.txt` sha256 `404a0468ce71ddb11a038776a4c8a1d537f57c9dbc62f5cca965bbeae225ef73`

## 2. Environment

- A clean Lima VM cloned for this audit from a fresh base: Ubuntu 24.04.5 LTS arm64, kernel 6.8, Apple Virtualization (vz), one VM at a time.
- The AppImage was placed in `~/Applications` by `linux/install.sh` (sha256 checked first), made executable and started by running the file (`linux/launch.sh`), as a user does from the file manager. xdg-utils was installed first (it is on every Ubuntu desktop).
- Session from `linux/session.sh`: XFCE 4.18 on Xvfb, a systemd user bus, the real gnome-keyring 46.1 Secret Service with a login collection and the gcr prompter, snap Firefox 162 as the default browser (Marionette on 2828), xdg-utils.
- Model servers are local stand-ins (`common/standin_model.py`): a keyed one on 127.0.0.1:18443 (dummy key in a file outside the evidence folder, logged only by its fingerprint `9a1b7710ad7c`), a keyless one answering as Ollama on 127.0.0.1:11434, a keyed one on 18444 for the variable-named row and two on 18445/18446 for the error paths. No hosted model, account or real credential was used.
- `scratch_instance` is false: the app instance is the normal per-user one on a clean machine, with the real Secret Service. Credential deletions (FD-a/FD-b/FD-c, the wipe before the upgrade pass) were made only inside this audit's disposable guest, after `fdguard.sh` checked the host name, the virtualisation and the target paths.
- Drivers: `packaging/acceptance/ui_audit` (main `13561f69`: `linux/session.sh`, `install.sh`, `launch.sh`, `browser.py`, `secret_service.py`, `common/standin_model.py`, `mcp_call.py`, `evidence_index.py`) and this cycle's hand-run scripts (the B8-01 set `b801/` as used for the 29e29c73 confirmation, with the guest-name guard adapted, and the audit steps `ua29/`). 

Evidence passes: `a-ai` (clean: H-1, WX-1, WX-2, the short B8-01 set and FD-a, journeys, authority, packaging, restart, removal; the first, failed launch attempt is kept apart in `a-ai/attempt1/`, see H-1 in section 9) and `a-ai-up` (the same VM after removal and wipe: 0.1.11 GA AppImage, file replaced, H-1 on the upgraded app, kept state, U-states, removal). Each pass folder has a `SHA256SUMS` from `common/evidence_index.py`, run inside the VM with the dummy keys and the agent token files as `--secret-file`; it found no secret and no unredacted launch code. A scan for the dummy key's text in the app's data folders found 0 files (`d-plaintext-scan.txt`). Screenshots and raw evidence are not committed; paths below are relative to the evidence root.

## 3. Retests

### H-1 (watch item): does the browser open on the FIRST Start & open?

- Clean install (after the harness quoting fix, with no Start & open pressed before): launcher window up 3 s after the file was run; **browser up 3 s after the first press**. PASS. `a-ai/c00-first-start.txt` sha256 `ee8833729fa75fde91c89cf96c30f668d4d2342a8e1268e201061a77bfdd20cf`; `a-ai/shots/c00-L4-after.png` sha256 `a33d2364d9af7acf589f6bd83a5f8c3868d6cb37f32447550473ed1b3f7a29b5`
- Upgraded from the 0.1.11 AppImage: **browser up 3 s after the first press**. PASS. `a-ai-up/up0-first-start.txt` sha256 `11fdbe30bfa0a5e08765c840ce2d12d44f527f857591aa81249f528d869632ea`; `a-ai-up/shots/up0-L4-after.png` sha256 `2292720c1581d73d3c716114da4ded9f1b2f1ae7a04e63f59cd2e0887c03559d`

### WX-1 (launcher › Check this device, the llm row)

- Nothing configured: "llm : No model is chosen yet: Sidekick answers only from this app's own help and your documents, without a model. …"; no hosted free-key advice. PASS. `a-ai/shots/c01-check-device-fresh.png` sha256 `3da97d747f300a3f74cb65dc98c2e7d8ecb807ab428867fd6ebaaf3d26d82cd4`
- Keyed in use: "qa-keyed-1 at http://127.0.0.1:18443, selected in Settings › Models." / "key: saved, encrypted, with this app's other keys; it can be read now. …". PASS. `a-ai/shots/wx1-keyed-launcher.json` sha256 `5a57eceb94acf2d95b68fb27526fe2ce21fb087f23d1e4a394adaed1156d811f`
- Locked + cancelled (S3a): "… but it cannot answer now: its key cannot be read (the app's credential store is not open)." PASS. `a-ai/shots/S3a-launcher.json` sha256 `8f141b98b0898f4552d543d6073a4d10e9efbab7401d03134fcc3a625bc6d3c5`

### WX-2 (launcher › AI agents › Connect)

Same text as on the deb: "Connected: qa-launcher-agent It may read: projects.read, missions.read, sources.read. It stops working in 30 days. …"; the settings show only `command` and `RAILS_TOKEN_FILE` (the helper path is the state folder's copy). PASS. `a-ai/shots/wx2-connected.txt` sha256 `4157f2886b49920592b4aef774e27829d4e360908ac87907583256e76b74b133`; `a-ai/shots/wx2-agents-view.txt` sha256 `878e0f7b055ce300881dccfa037ab4aece51b6b9186c7b16ffa74a4aad16976d`

### B8-01: model status, configured versus available (owner decision B8-01)

Every state was set up on the installed app and read on all surfaces (Today, Overview, Your context, Settings › Models with Test, Sidekick, the launcher's Model view with Test, and Check this device). The table gives the web status of the selected row and the requests the stand-in logged in that state (a request only happens when the app really sends).

| State | What was done | Seen (web status of the selected row, and the pill on Models and Overview) | Requests at the stand-in | Evidence |
|---|---|---|---|---|
| S2 | keyed row authorized (typed key), open | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 11 (key fp 9a1b7710ad7c) | `a-ai/shots/S2-web.json` sha256 `1e8dc4a694c5c2708ea50767c3ac86212a56691d4efd7784ceaa742b30c18e36`; `a-ai/S2-standin-keyed-delta.jsonl` sha256 `dd75d7facc94c6859c75472aab957f5a7a361698d29e6a007793b6d63b6b6ad5` |
| S3a | keyring locked at start, prompt cancelled | `key_inaccessible`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `a-ai/shots/S3a-web.json` sha256 `8409600665ac04dfb9bac7c45b8378740b7040e58cbda0dc6301f7de36b6d3ff`; `a-ai/S3a-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| R | unlock and Start & open, Today watched, no reload | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 9 (key fp 9a1b7710ad7c) | `a-ai/shots/R-web.json` sha256 `21c73594625070416a3e3ae4c4004ccee0dfe72202d351c3d44c42b2e2023383`; `a-ai/R-standin-keyed-delta.jsonl` sha256 `730df5c623ce725de08f87fd89660abdc4aad19343dda24440d5f9e505c88ec2`; `a-ai/shots/R-page-watch.json` sha256 `d8a335c5ced4e61a83964d14ff3dced78a9b85ee8322f68163ebdb801cb93835` |
| S9a | kept-key row at plain http outside, open | `https_required`, key `readable`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `a-ai/shots/S9a-web.json` sha256 `4ef833ecf5c63179c28087abedf87bc730e094e58a2db27423cc6d6a25158d7b`; `a-ai/S9a-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| S9b | the same, closed | `https_required`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `a-ai/shots/S9b-web.json` sha256 `65aced2868fc45bf4d6aea967c99ceda17e37045a8f76ad3e25fce9543e35443`; `a-ai/S9b-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| S8b | blank re-Authorize, closed ('Save anyway') | `none`, key `readable`, key_stored true, answering this row; pill 'Selected'; 'Its saved key was kept.'; after unlock (R8) the kept key answers | 1 (key fp 9a1b7710ad7c) | `a-ai/shots/R8-web.json` sha256 `dc877856c0c62a5c5748c747e2c9f92e5479a0e11a1db18dbbffc98473108569`; `a-ai/R8-standin-keyed-delta.jsonl` sha256 `22c0f715350a68896f9c7bc71bd737b9a3478ee2a9b88df61ebcb67cae2561af`; `a-ai/shots/S8b-reauth-2-save-anyway.txt` sha256 `3d926be7d365eef61a8ae4134faa7235e7b85d1a474cd5e71733faccd6a3bba4` |
| S8f | re-Authorize with the remove box ticked | 'Its saved key was removed.'; the row is kept with key_stored false | — | `a-ai/shots/S8f-remove-2-save-anyway.txt` sha256 `a2fcbaf891e68f0dc1341a393af6a4fab4f521ef04c57c74043ee6c224d39830`; `a-ai/shots/S8f-after-items.txt` sha256 `e3391e070786481425fde151350ed008f646e2dbaa54a4e3dce7022ea3f80db6` |
| F1 | row naming OPENAI_API_KEY, started without it | `key_missing`, key `missing`, key_stored false, answering none; pill 'Selected · key missing' | 0 | `a-ai/shots/F1-web.json` sha256 `04a1e91ab7954b192704df976642e4fb364a6498268a6cab363ffeabbd38a73a`; `a-ai/F1-standin-env-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| FD-a | the row's encrypted key file removed (item kept), locked and cancelled | `key_missing`, key `missing`, key_stored true, answering none; pill 'Selected · key missing' | 0 | `a-ai/shots/FDa-web.json` sha256 `f6330dcd9f2409e5f70f6d92a66dcf57f34a9d998e2560a9859c54036a537317`; `a-ai/FDa-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `a-ai/shots/FDa-guard.txt` sha256 `dbd80a0ee57804172c5e4aeb7ad010210c12776d65443dc6d0caea66e4e0fc32`; `a-ai/shots/FDa-launcher.json` sha256 `c162a82a2792c81fd04874e4b90a8cc88c8d4451a61eda83fa5c36d404f46b41` |
| RFa | unlocked: the key is missing | `key_missing`, key `missing`, key_stored true, answering none; pill 'Selected · key missing' | 0 | `a-ai/shots/RFa-web.json` sha256 `782de0284e33a2f5392b451f4464251b892951cb559517cdb8ecaff0d5b03ba7`; `a-ai/RFa-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| RFa2 | key typed again, Authorize (test only) |  | 2 (key fp 9a1b7710ad7c) | `a-ai/RFa2-standin-keyed-delta.jsonl` sha256 `05e0783541f0eb94fe00526065cd3b5d2a1b4c92e42b1c81c2b7efd473856631`; `a-ai/shots/RFa2-items.txt` sha256 `7e7e25f68ddb9263d22e1c9549f8f88aa00428f47f2ca21dd75026d6d6e4387d` |
| U2 | upgraded; the 0.1.11 variable-named row (OPENAI_API_KEY), app started WITHOUT the variable | `key_missing`, key `missing`, key_stored false, answering none; pill 'Selected · key missing'; 'Selected · key missing … the variable OPENAI_API_KEY is not set for this app' | 0 | `a-ai-up/shots/U2-web.json` sha256 `8d0bb19499f1bf47d9f03a4b2d01b895feac669f4d160a3659d20bfbd6d23f57`; `a-ai-up/U2-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| U1 | the same, started with the variable set | `none`, key `readable`, key_stored false, answering this row; pill 'Selected' | 9 (key fp 9a1b7710ad7c) | `a-ai-up/shots/U1-web.json` sha256 `e76f1e2f11b4cd14bd042a4dda92143466e8a6f600163c76b69848b8d29f7a93`; `a-ai-up/U1-standin-keyed-delta.jsonl` sha256 `f8208f41f6ff0f446694996996ac3798db0ec04102df27e9be12e2e2eb077e44` |
| UK | a key typed in 0.1.12 Settings › Models, Authorize (test) | 'Authorized … Test: The model answered.' | 2 (key fp 9a1b7710ad7c) | `a-ai-up/UK-standin-keyed-delta.jsonl` sha256 `85ca0314f0dcfc0ecbdbef8a9e23cbb190359174176865a72027514f1d227205`; `a-ai-up/shots/UK-auth-a1-after-authorize.txt` sha256 `64ce28d1d809f29df08ff01380ca311a4c899ac63271b4e42c68e8f68665ad8e` |
| U3 | keyring locked, unlock prompt cancelled | `key_inaccessible`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `a-ai-up/shots/U3-web.json` sha256 `f4466edc8e03e03ac09b79418f080fd4099c9021ef2eaf7d86a7347331ea0794`; `a-ai-up/U3-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| U-R | unlock, Start & open: the kept key, no re-entry (same row id as U3) | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 9 (key fp 9a1b7710ad7c) | `a-ai-up/shots/UR-web.json` sha256 `d8c69222f5a0fb0076024d7316652c5c2e7dd288142d959d6c704273d78fc4c8`; `a-ai-up/UR-standin-keyed-delta.jsonl` sha256 `f8ba938c48e7daf6b1777301ebffa6c197a9e5e404c93f2e6ff0f33f05034de9`; `a-ai-up/shots/UR-items.txt` sha256 `1f8e158281c87e6bf4bfe2f9fa9c4f02fec9cd0593f1f71e88da27459e6b4a26` |

The FD-a page, pill and Sidekick texts equal the deb's word for word once row ids and ports are normalised. FD-b, FD-c, KM, CTL and S6a/S6b were run on the arm64 deb (the same UI and sidecar code); the AppImage set is the short one the brief allows.

### Earlier Linux findings (20c9a0cf audit)

| ID | Item | On this installer |
|---|---|---|
| L-1 | launcher silent after a cancelled keyring prompt | fixed (as on the deb) |
| L-2 | 'opened in your browser' when the opener failed | not re-run here (seen on the arm64 deb) |
| L-3 | raw UTC ISO times in Source health | still present (open below) |
| L-4 | removal leaves data and keyring item, unannounced | still present (open below) |
| L-5 | hosted key advice while a local server answers | fixed (WX-1 above) |
| L-6 | 'keychain' on Linux | fixed |
| L-7 | refused key framed as not a model server | still present (open below) |
| L-8 | ⌘K hint on Linux | still present (open below) |
| L-9 | 'N of 4 left' above five steps | still present (open below) |
| L-10 | 'Release, release line r0-prime.' | still present (open below) |
| L-11 | About / Legal counts and internal path | still present (open below) |
| L-12 | other product names | still present (open below) |
| L-13 | contradictory banners after the app quits | still present (open below) |
| L-14 | launcher 'May read:' for write and install grants | still present (open below) |

### Known list (confirmed, not re-reported)

| Item | On this installer |
|---|---|
| F-L1 (a row allowed but not selected reads 'Allowed, not selected', `needs_consent`) | not re-run here (arm64 deb) |
| N-FD2 (launcher hint 'Leave it empty to keep the key already saved for this address and model') | present (launcher Model view) |
| WC-1 (by design) | as designed |
| WC-2 ('Test it there' in Sidekick's FD-a answer) | present |
| F1 (a row naming a variable, started without it: `key_missing`, 'the variable OPENAI_API_KEY is not set for this app') | present, truthful: see the B8-01 table |
| MI-13 analogue (quiet hours kept only in 0.1.11's page storage) | seen in the upgrade: quiet hours show '—' after the upgrade; 0.1.11 had lost them on its own restart already (section 4) |
| CO-9 ('it answers your questions' while the key cannot be read) | fixed: the keyed row reads '… selected in Settings › Models.' and, with the store closed, '… but it cannot answer now' |
| CO-10 (About component list: 'Projects UI bundle (agentic_os/projects_ui) 0.8.8' and the '… local macOS candidate …' note, on Linux) | present |
| WF-1, O-1, O-2 | not applicable to Linux |
| Interactive views in the bytes but not reachable on the desktop | confirmed, not a finding (section 6) |

## 4. Journeys

- First start: H-1 above. Running the file a second time raises the one window (1 process, 1 window). `a-ai/second-launch.txt` sha256 `44b8ae9cc0f106ee7f8a2b002324c1133d0cdd69e9ca4b66c430c7b5e141e2be`
- Model: local detection "Ollama at http://127.0.0.1:11434"; keyed address authorized; Security names the Secret Service. `a-ai/shots/d10-local-detect.txt` sha256 `fcdd9f104944098ced8d46c9ffe59ca76b3c2ca9ddfaec5d962a70c8b687040e`; `a-ai/shots/d11-keyed-authorized.txt` sha256 `fcdd9f104944098ced8d46c9ffe59ca76b3c2ca9ddfaec5d962a70c8b687040e`; `a-ai/shots/d12-security.txt` sha256 `ed8fdde6fc1955e70931b5de833f152f994bd224807a46f129e6a09ae8db528b`
- Folder 'Added QA Notes: 1 indexed'; Sidekick cites "[1] plan.txt:1-3"; the quoted lines show under it with no click. `a-ai/shots/d13-folder.txt` sha256 `dbc241c84c103e2f79173eb4b72b44d66aa54850d1f161669eadeb0bae531cce`; `a-ai/shots/d14-sidekick.txt` sha256 `13b49dca2e6195aa24ca154ba3e8bab2f6064072906540ad5ad82f44d1aab277`; `a-ai/shots/n6-answer.txt` sha256 `1bb7a36943c0ad2aa216b910b25b1f3331ac7fe495352ae8236ec6b933d63005`
- Agent, reminder 15:30 local, quiet hours 22:00–07:00; restart keeps them. `a-ai/shots/d15-agent.txt` sha256 `56b801bce99284ddcd92cfe6a050503df0bb0ef18fcf3cfe994ee1ef056f3109`; `a-ai/shots/d16-reminder.txt` sha256 `f3603453a4185b3918b8694285ac4f11e472a71d446ccc268cc4b4ada9639385`; `a-ai/shots/d17-quiet.txt` sha256 `a33af3a2cde95a7621d606a810c6ac9aef1250f5a1a982304ae89a68ef8bf67c`; `a-ai/shots/r1-notif.txt` sha256 `36180ab4993505f59e15162c7da0f9967cc4b460b0d147fc8609edc87c881a2a`; `a-ai/shots/r1-agents.txt` sha256 `1f9fdba3a5aefb463e04c467e3db64a23eb4c43e7cecb00855b777be89133915`
- Layouts 1228/768/500 px and narrow launcher: no overflow; keyboard pass on the launcher passes. `a-ai/shots/ly-mobile-approvals.txt` sha256 `c77ecde39bfac1a7af909208b9ab9efe196fdf2c4b98f170ef54b762c4feadbd`; `a-ai/shots/kb3-tab3.png` sha256 `4bac5cd30779e21f06bcb5381259ad7bc3809cfec45975f0eadc7eed28562573`
- Error paths as on the deb (401 framing L-7; 404; hosted confirmation; server down honest); revoke removes the encrypted record. `a-ai/shots/e1-wrong-key.txt` sha256 `0866a93c4e01436ac77624424687bae63e38832a4aa6197fb1f7a478ed7ce857`; `a-ai/shots/e2-unknown-model.txt` sha256 `203e136f5d3f0e818ea6438ac76ca5dac63c7d457dd87f718ef50c64cc8caf25`; `a-ai/shots/e3-hosted.txt` sha256 `e1bec77ad42f276483953228324d0714e2895637232e5e5d5dadb1234950879d`; `a-ai/shots/d104-server-down-sidekick.txt` sha256 `6c6db57925608c1fd19dc9a5a83879c24fe8dfc1413a329b3a863df5ee27724e`; `a-ai/shots/d106-revoked.txt` sha256 `eb0e30e88b3b11ef3c63ee226bf1be3c27090af47903e87defbf99d6ec0c7462`
- Sweep of 39 views and tabs: 0 flagged. `a-ai/shots/S1-sweep.json` sha256 `f7d92618d7e3fdbaacba4b2ee9fd6d6c6a7ce6324fe4bb27c25b4f6d9df49345`
- Removal (the AppImage file deleted): data folders, token files and the keyring item remain (L-4). `a-ai/rm-leftovers.txt` sha256 `752c6ef3af78f3eb7e648a535368b468e65df1b336f5d74b5305ac1306e351a2`
- Upgrade (the 0.1.11 GA AppImage file replaced by the 0.1.12 file in ~/Applications; `Agentic Apps R0-prime_0.1.11_aarch64.AppImage` sha256 `9c4c9a849c2a65338959ba01d484e088490dc317149ddaa0b9d14328060c6eb6` equals the digest published on the 0.1.11 GA release). 0.1.11 state made first: a folder place, a reminder 'tomorrow at 15:30', quiet hours, an agent `qa-agent-0111` with apps.use, apps.install and apps.records.write, and a keyed model row whose key is named by `OPENAI_API_KEY` (0.1.11 on Linux keeps no typed key: its Models page says the key is managed by the operator). `a-ai-up/u0111/model-egress-0111.json` sha256 `ad43895fc93cc9fcc5e668bc98ca6aee755a1c0ac8c8ddba8f67a47e09f5c530`
- After the upgrade the reminder, the agent (with exactly its tools, section 5), the folder place and the model row are kept. The reminder 0.1.11 had misparsed as 09:00 UTC is kept with an honest note: "An earlier version of the app set this as 09:00 UTC. If you meant that hour on your own clock, mark it done and set it again." `a-ai-up/shots/u12-today.txt` sha256 `ed9e8c8868cab83faa8b99e8241218e01b0eba2c136c04825af47400fc0aa188`; `a-ai-up/shots/u14-agents.txt` sha256 `6a2bb9b0d38d1491fe01ac9a82223aaf0dd7e97484c6f523678e29098fa01cff`; `a-ai-up/shots/u15-folders.txt` sha256 `d5c77fca54aeda4c113bb4b1aa19b513dd6bc1368bb21aba5c3e67fd95e3b93b`; `a-ai-up/shots/u16-models.txt` sha256 `fea82ba304cc00d00a0aa3441d17911c6ad2cc7117c5e09de5e7c1cbee46c20e`
- Quiet hours show '—' after the upgrade: 0.1.11 keeps them only in its page's storage, and the 0.1.11 app had itself been restarted (with the variable) before the upgrade, which already loses them (new port, new origin). Not a 0.1.12 loss; 0.1.12 keeps them across restarts (above). `a-ai-up/shots/u13-notif.txt` sha256 `869c8d2131855bbfd8264d18e877bbb8f01bfab33f643dd39a7e842c28bddcc7`
- The model statuses after the upgrade (U2, U1, UK, U3, U-R) are in the B8-01 table: true in each state; the kept key answers after unlocking with no re-entry.

## 5. Authority (both directions)

Same agents and checks as on the deb, through the rails-mcp copy in the app's state folder.

- Tool lists match the grants. `a-ai/m-list-qa-agent.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`; `a-ai/m-list-launcher-agent.txt` sha256 `bae9278afe43892da72d17723822add230ed01b1fb23bbb951c1fd65f5921a26`
- Proposal pending, approved in the page: "Done and verified — Verified by reading it back yes". `a-ai/m-propose.json` sha256 `8e13540c19700253f4b65c6d92d179cf889ea701fe8aa0c0cf37b31a32f61fea`; `a-ai/shots/au2-review.txt` sha256 `1800ed8f22a87e27616590294e27c0df6c5dbe3564203f0aed4b05d5969ad701`; `a-ai/shots/au3-approved.txt` sha256 `ef68db6abbec89791c53e96af2a728096dcdde7b15d4503cb5bb04bd380b51ba`
- Inside a grant, no prompt: record saved at once; "Nothing is waiting". `a-ai/m-state-add.json` sha256 `1e812226c794cdee867a2fa67dd2635efee3f5c2acf4b7501a7f7a1f89524f0e`; `a-ai/shots/au4-approvals-after-write.txt` sha256 `7aa8aa7373a02608a6cbf3a76c065d7ba7384136a2067b34c1638c614189f468`; `a-ai/shots/au6-visit-notes.txt` sha256 `d0fa239da15273cc3c5e30d2760f2eaadec7e8b6297774b9503ad5ccf14f5624`
- Outside a grant, refused ("not offered that capability"). `a-ai/m-state-list-denied.json` sha256 `4d1c56ba2c61d14c44ff4cf11c147056fac15a5e65c37cb7b46cf64716951a61`; `a-ai/m-launcher-propose-denied.json` sha256 `cb2e7f1012c17ef0b45fc6b3a21fe3f8f247f513c138ae7f8d25f8288203e26e`
- The 0.1.11 agent keeps exactly its tools after the upgrade. `a-ai-up/m-list-agent-0111-after-upgrade.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`

## 6. Interactive UI (v0.5.27) on the desktop edition

The interactive-view renderer ships in the served bundle (section 7), but on the desktop edition no path opens an interactive view: views come from a products registry (`AGENTIC_OS_PRODUCTS`), the desktop sidecar does not set one (its environment carries only `AGENTIC_OS_HANDOFF` among the app's variables), and with a valid session `/api/products` and `/api/products/interactive/…` answer 404. Per the known list this is not a finding, and these are not desktop features.

| Check | Result |
|---|---|
| Open an interactive view from Sidekick; scoped questions about a step, an assertion or selected evidence | not exercisable: no view source on the desktop edition |
| Persistence of views across restarts | not exercisable; native state persistence passes (section 4) |
| Navigation to evidence | native route: 0 clicks: the quoted lines show under the citation '[1] plan.txt:1-3' ('Show the passage' is open by default; one click folds it) |
| Layouts and accessibility | layouts and the launcher keyboard pass pass (section 4); no automated accessibility checker |
| Authority inside views | not exercisable; the app's authority paths behave correctly in both directions (section 5) |

## 7. Packaging matrix (from the installed bytes)

The frozen sidecar archive was read with PyInstaller's own archive reader on the controlling machine; served files were fetched from the running app; routes were fetched in the signed-in page.

| Component or capability | Status | Evidence |
|---|---|---|
| Projects UI bundle v0.5.27+12d43f51 | shipped | frozen `agentic_os/projects_ui/`: `assets/index-BFJulWVC.js` `0097f5e7c89bcb63740f1bc4ac82189b8e7ed04e391223f4f47277a880f49a9c` (613474 bytes), `assets/index-COFW0FN6.css` `4d682649…`, `assets/mockDashboards-*.js` `6959df5e…`, `index.html` `069f2c3b…`, `.pinned-sha256` `e7595bb9…`, equal on all four Linux installers; the running app serves the same JS (`a-ai/pm-served-assets.txt` sha256 `cf9629b237aacb869b8a11b7d7fd44c6132596f5a1e1a1058bce8a83bfa2b8d2`); About pin `v0.5.27+12d43f51` |
| Interactive components in the served bundle | shipped (inert) | the app chunk contains `aos.interactive-view/v1` (2), `/api/products/interactive/` (1), `interactive_view` (10) |
| Interactive-view endpoints (`agentic_os.products.routes`, `agentic_os.products.interactive`) | present, not mounted | mounted by `agentic_os.projects_api` only with a products registry, which the desktop sidecar does not set; `/api/products*` answer 404 with a session (`a-ai/pm-routes-session.txt` sha256 `c45a74488829371fb25b3a7356b9a1cdba42a739aad4178cc781a3fa13d623f2`; `a-ai/pm-sidecar-env-names.txt` sha256 `2a1b4396db7e5f6cfd10fb027cd7d6dd78ae8bb3fb4280c1561c5e9c60b02992`) |
| Scoped Sidekick review turns (`review_turns`) | present, not mounted | served only under the products routes |
| Durable investigations / Mission discovery (`agentic_os.mission.api`, `sentinel_ids`; `mission.security_timeline`) | in the archive, not served on the desktop | `/missions*` are not app routes (401 at the session gate) |
| App definition capabilities (`app_definition_capabilities`) | shipped | used by the Applications approvals (section 5) |
| UI data source | sample | `/api/ui-config` reports `data_source` `sample` (`a-ai/pm-ui-config.txt` sha256 `e4521944b354beb7dacf960cba7e76575f6bff03c5f09f38f26181fa2bdacff5`) |
| Edition boundaries | kept | no server-only route is served on the desktop |

## 8. Findings

No Blocker and no Major.

| ID | Severity | Status | Finding | Evidence |
|---|---|---|---|---|
| L-3 | minor | open | Source health shows times in raw UTC ISO-8601 (for example '2026-12-31T23:39:53+00:00'), not the user's zone | a-ai/shots/h3-sources-health.txt sha256 14981ca659b293928598ca8029d838ba03520639a1339d010159d94bdd7298b5 |
| L-4 | minor | open | Removing the app leaves all user data, agent token files and the keyring item, and nothing in the app says so (the Retention text says they are deleted with the app's data) | a-ai/rm-leftovers.txt sha256 752c6ef3af78f3eb7e648a535368b468e65df1b336f5d74b5305ac1306e351a2<br>a-ai-up/rm-leftovers.txt sha256 a29a6dda16836642513d75b3542d4126d900a707915c7b1bab5e0f53a3b3aa0f |
| L-7 | cosmetic | open | A refused key (HTTP 401) is still framed as 'The address did not answer like a model server: The server refused the key (HTTP 401). Check the key.' | a-ai/shots/e1-wrong-key.txt sha256 0866a93c4e01436ac77624424687bae63e38832a4aa6197fb1f7a478ed7ce857 |
| L-8 | cosmetic | open | Search box shows the macOS shortcut hint (⌘K) on Linux | a-ai/shots/S1-00-today.txt sha256 f995d1fb34035922b727542174b44749ccb26a0d327f5fb5643416eba6d597bf |
| L-9 | cosmetic | open | 'N of 4 left' (for example '4 of 4 left', '2 of 4 left') above five numbered setup steps | a-ai/shots/S1-00-today.txt sha256 f995d1fb34035922b727542174b44749ccb26a0d327f5fb5643416eba6d597bf |
| L-10 | cosmetic | open | Launcher line 'Release, release line r0-prime.' | a-ai/shots/c01-check-device-fresh.png sha256 3da97d747f300a3f74cb65dc98c2e7d8ecb807ab428867fd6ebaaf3d26d82cd4 |
| L-11 | cosmetic | open | About / Legal: '451 components listed' versus '455 of 455 entries', and the shipped Licenses/NOTICES_MISSING.md cites an internal repository path (packaging/DECISIONS-REQUIRED.md) | a-ai/shots/ab1-about.txt sha256 6acbf0d31fe0bf2b1ebadfab20ff19d1cbe73143eefbf8c163468416f3c26241 |
| L-12 | cosmetic | open | Other product names: keyring item 'rAIls Apps credential store key', launcher check header 'ReDevOps — device readiness' | a-ai/shots/c01-check-device-fresh.png sha256 3da97d747f300a3f74cb65dc98c2e7d8ecb807ab428867fd6ebaaf3d26d82cd4<br>a-ai/rm-leftovers.txt sha256 752c6ef3af78f3eb7e648a535368b468e65df1b336f5d74b5305ac1306e351a2 |
| L-13 | minor | open | After the app quits, its open page shows contradictory banners: 'This page keeps trying and refreshes by itself when the app answers again' and 'this page cannot reconnect on its own' (as DMG MI-2) | a-ai/shots/c1-after-close.txt sha256 43606d4fc2cc5c940c214116aadc5df0d751743926e0721a9525b20a3f115bf5 |
| L-14 | minor | open | Launcher AI agents list prefixes every agent's grants with 'May read:', also for write and install grants ('May read: apps.use, apps.install, apps.records.write'); the grant names are exact and the browser Agents page describes each truthfully | a-ai/shots/wx2-agents-view.txt sha256 878e0f7b055ce300881dccfa037ab4aece51b6b9186c7b16ffa74a4aad16976d |
| L-16 | minor | open | Activity says 'Nothing has happened here yet. Missions, approvals and connected apps record what they do here.' after an approved install ('Done and verified') and an agent's record write; the approval and the record are shown truthfully on Approvals and on the application's page (also so at 20c9a0cf, not reported then) | a-ai/shots/au7-activity.txt sha256 1ab57479dbf9a5352264ca4d5b6a9c7e6381d1246ff22808b726ae24155825d8<br>a-ai/shots/au3-approved.txt sha256 ef68db6abbec89791c53e96af2a728096dcdde7b15d4503cb5bb04bd380b51ba |

L-15 (the AppImage's silent exit without libEGL) could not be observed here: the arm64 base has libegl1. It is a property of the AppImage on any host without libegl1 and is recorded on the amd64 AppImage.

## 9. Harness defects

Not counted as findings.

| ID | What | Handling |
|---|---|---|
| H-1 | first.sh passed the AppImage path unquoted; the path has spaces, so launch.sh failed ('setsid: failed to execute …/Agentic') before any Start & open | quoted; that attempt's evidence moved to a-ai/attempt1/; H-1 rerun from a launcher never pressed before |
| H-2 | the keyboard pass ended with Enter on the focused Stop button, which stopped the app, so the steps after it (Source health, error paths) failed | jr3.sh presses Start & open after the keyboard pass; those steps rerun (jr3b.sh) |
| H-3 | the 0.1.11 GA app takes no typed key on Linux, and its file:// launch page cannot be opened by snap Firefox | variable-named key; a copy of the launch page opened and deleted (as on the deb) |

## 10. Not covered

- Interactive views: not exercisable on the desktop edition (section 6).
- FD-b, FD-c, KM, CTL, S6a/S6b and the no-session-bus case: run on the arm64 deb (same code).
- Automated accessibility checking; real hosted providers; Wayland / GNOME Shell.
- The snap packages: outside this audit's scope.

