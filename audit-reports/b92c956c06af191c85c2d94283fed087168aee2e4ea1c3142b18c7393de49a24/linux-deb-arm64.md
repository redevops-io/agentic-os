# Real-build UI audit: Agentic Apps R0-prime_0.1.12_arm64.deb (Linux deb, arm64)

| | |
|---|---|
| Installer | `Agentic Apps R0-prime_0.1.12_arm64.deb` (56466114 bytes) |
| sha256 | `b92c956c06af191c85c2d94283fed087168aee2e4ea1c3142b18c7393de49a24` |
| Origin | native-packaging run 53044293557 at the freeze commit, `release_state=release`; artifact `redevops-ubuntu-24.04-arm`. These unsigned Linux packages are the final release bytes. |
| Release | desktop 0.1.12, the requalification freeze `29e29c73` (PR #1351, merged to main) |
| Source commit | `29e29c73fc8e2941f107db9954f6d668b0a6640e` (tree `2734f86c5b9d4daf16ef39cc7ccb3f0c0145c5b8`, 0 dirty files) |
| Auditor | independent agent (Claude). Independent human review was not available this cycle. |
| Harness | `packaging/acceptance/ui_audit` at main `13561f69`, mounted read-only in the VM, plus the hand-run B8-01 and audit step scripts of this cycle (listed in section 2) |
| Result | H-1, WX-1 and WX-2 pass; B8-01 statuses are true in every state run. No Blocker and no Major. 11 open findings (5 Minor, 6 Cosmetic). |

## 1. Build identity (from the installed bytes)

The About record shipped in the package (`Licenses/about.json`, schema `redevops.about/1`, sha256 prefix `d2ce1a48`) reads, before any audit step:
build mode `distribution`, `release_state` release, platform `linux-arm64`, source commit `29e29c73…`, tree `2734f86c…`, dirty files 0, launcher version 0.1.12 (product record),
UI bundle pin `v0.5.27+12d43f51` (artifact sha256 `b75d19f350264e656502ee82e0d04999913a007e4f2e34c7ce1afc825038fb3b`, verified against the wheel), notices 451 components. `a-deb/about.json` sha256 `d2ce1a48372976e37cd89c03d657fa4b80175bc5f7479d40a91d2815e8a0719c`

Legal slots (read from the frozen payload on the controlling machine): every LEGAL slot is `approved-verified`; `source_access` is `offer-recorded`; `SOURCE-OFFER.md` names the commit `29e29c73` (3 mentions);
`THIRD_PARTY_NOTICES.txt` lists the context-runtime 0.7.5 component. 

Binaries: the 17 installed files equal the package's own bytes (0 differ) and `dpkg --verify` returns 0; the frozen sidecar archive sha256 is `23a057fa…`. `a-deb/installed-vs-deb.txt` sha256 `07d28e225dfcd51438b8157436ddf254ff799f0e80dc05058c680cebf990e6b1`; `a-deb/dpkg-verify.txt` sha256 `ac79a8585672bb60a14e2ba8bb385cc1dea78472175698a6ee83e7dae14d4ebe`; `a-deb/install.txt` sha256 `2b59acba7f1d74aaf30d265bbf1c80e2982b8f460076874fd09e9603393a95d3`

## 2. Environment

- A clean Lima VM cloned for this audit from a fresh base: Ubuntu 24.04.5 LTS arm64, kernel 6.8, Apple Virtualization (vz), one VM at a time.
- Installed with apt from the local file through `linux/install.sh` (sha256 checked first); started from the XFCE menu entry (gtk-launch); `desktop-file-validate` passes. The launcher was driven through tauri-driver where its element ids were needed, and with the mouse (xdotool) for the first Start & open.
- Session from `linux/session.sh`: XFCE 4.18 on Xvfb, a systemd user bus, the real gnome-keyring 46.1 Secret Service with a login collection and the gcr prompter, snap Firefox 162 as the default browser (Marionette on 2828), xdg-utils.
- Model servers are local stand-ins (`common/standin_model.py`): a keyed one on 127.0.0.1:18443 (dummy key in a file outside the evidence folder, logged only by its fingerprint `98c0ef9f3b50`), a keyless one answering as Ollama on 127.0.0.1:11434, a keyed one on 18444 for the variable-named row and two on 18445/18446 for the error paths. No hosted model, account or real credential was used.
- `scratch_instance` is false: the app instance is the normal per-user one on a clean machine, with the real Secret Service. Credential deletions (FD-a/FD-b/FD-c, the wipe before the upgrade pass) were made only inside this audit's disposable guest, after `fdguard.sh` checked the host name, the virtualisation and the target paths.
- Drivers: `packaging/acceptance/ui_audit` (main `13561f69`: `linux/session.sh`, `install.sh`, `launch.sh`, `browser.py`, `secret_service.py`, `common/standin_model.py`, `mcp_call.py`, `evidence_index.py`) and this cycle's hand-run scripts (the B8-01 set `b801/` as used for the 29e29c73 confirmation, with the guest-name guard adapted, and the audit steps `ua29/`). 

Evidence passes: `a-deb` (clean install: H-1, WX-1, WX-2, the full B8-01 set including FD-a/FD-b/FD-c, journeys, authority, packaging, restart, no session bus, purge) and `a-deb-up` (the same VM after purge and wipe: 0.1.11 GA, upgrade, H-1 on the upgraded app, kept state, U-states, purge). Each pass folder has a `SHA256SUMS` from `common/evidence_index.py`, run inside the VM with the dummy keys and the agent token files as `--secret-file`; it found no secret and no unredacted launch code. A scan for the dummy key's text in the app's data folders found 0 files (`d-plaintext-scan.txt`). Screenshots and raw evidence are not committed; paths below are relative to the evidence root.

## 3. Retests

### H-1 (watch item): does the browser open on the FIRST Start & open?

- Clean install: the launcher window came up 2 s after the menu entry; Start & open pressed once with the mouse; **the browser was up 4 s later** at Today (1 Firefox process). PASS. `a-deb/c00-first-start.txt` sha256 `33511aa3c864e7fc59e11ac43e924cf59675cf008b4822ba7b2de967ec815144`; `a-deb/shots/c00-L4-after.png` sha256 `dfbbfe79d330b21d40346809723358ff511a10eecce1fe156c18c383324b8e77`
- Upgraded from 0.1.11 (Firefox closed first): **browser up 3 s after the first press**. PASS. `a-deb-up/up0-first-start.txt` sha256 `9f643a4c71dede0a59fcb108c594c033ef75104ac002eab63d09054a0aa7998e`; `a-deb-up/shots/up0-L4-after.png` sha256 `2b85059042d5661a2b886c6686783d8d374c75a258c2e149299cd334bb2fae28`

### WX-1 (launcher › Check this device, the llm row)

- Nothing configured: "llm : No model is chosen yet: Sidekick answers only from this app's own help and your documents, without a model. → to add one, open Settings › Models (or the Model view in this window) …". The hosted free-key advice is gone (L-5 fixed). PASS. `a-deb/shots/c01-check-device-fresh.png` sha256 `8dfc103d8f1487e45d2683e1df4dbcd14ee4f419b814974d9bb79971b525cb52`
- Keyed model authorized and in use: "llm : qa-keyed-1 at http://127.0.0.1:18443, selected in Settings › Models. key: saved, encrypted, with this app's other keys; it can be read now. The key that unlocks them is in your desktop's keyring (Secret Service), in an item that belongs to this app." PASS. `a-deb/shots/wx1-keyed-launcher.json` sha256 `280032ecc5b4cc0a24932f54bc0d51d2545bda662ac66ad807c70f9dd894a1f4`
- Keyring locked, prompt cancelled (S3a): "… selected in Settings › Models, but it cannot answer now: its key cannot be read (the app's credential store is not open)." and "key: … cannot be read now: Your keyring stayed locked (the prompt was dismissed) …". PASS. `a-deb/shots/S3a-launcher.json` sha256 `035250a0249c132da65672512d37ef1b83fc5ec51e6eb717935c75b6c44f2ad9`

### WX-2 (launcher › AI agents › Connect)

"Connected: qa-launcher-agent It may read: projects.read, missions.read, sources.read. It stops working in 30 days. Copy the settings for your client: they hold no credential, only where the agent's private token file is on this device and the helper that reads it." The settings show only `command` (the app's rails-mcp helper) and `RAILS_TOKEN_FILE`. PASS. `a-deb/shots/wx2-connected.txt` sha256 `735567600f863644feb441457764f6effda8be3fc8b31f32c4463e8d07bad5df`; `a-deb/shots/wx2-agents-view.txt` sha256 `b96dd95ae5d4884ee48a232bbc157cac87a2f3e7c0efbd07a08a976cbaae5cbb`

### B8-01: model status, configured versus available (owner decision B8-01)

Every state was set up on the installed app and read on all surfaces (Today, Overview, Your context, Settings › Models with Test, Sidekick, the launcher's Model view with Test, and Check this device). The table gives the web status of the selected row and the requests the stand-in logged in that state (a request only happens when the app really sends).

| State | What was done | Seen (web status of the selected row, and the pill on Models and Overview) | Requests at the stand-in | Evidence |
|---|---|---|---|---|
| S1c | keyless local server (Ollama stand-in) selected, keyring locked and prompt cancelled, no saved key | `none`, key `none_needed`, key_stored false, answering this row; pill 'Selected' | 9 (no key sent) | `a-deb/shots/S1c-web.json` sha256 `697bfec88ef395511bbb45ea17a355f6b01fc34cea32793eecf52cee6e7a210c`; `a-deb/S1c-standin-local-delta.jsonl` sha256 `4691281c94d9c2b15acc754540d7adc57980d987263d6a38b76475d317e50611` |
| S2 | keyed row authorized (typed key), open | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 11 (key fp 98c0ef9f3b50) | `a-deb/shots/S2-web.json` sha256 `56865765d1b98b1a476b3aa0e201cd4888885abb9ac7d0eb3bd245b06959b9eb`; `a-deb/S2-standin-keyed-delta.jsonl` sha256 `42ffbbb372eff6273059f72cf4ea650cf370c0e877736b16c87ca7650b90f50f` |
| S3a | keyring locked at start, prompt cancelled | `key_inaccessible`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `a-deb/shots/S3a-web.json` sha256 `d5a1766c58ba1a554879ae8e615f06f134f20a08e50aadcfa7586b0ed4ed5e17`; `a-deb/S3a-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| R | unlock and Start & open, Today watched from before the unlock, no reload | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 9 (key fp 98c0ef9f3b50) | `a-deb/shots/R-web.json` sha256 `ddbc01823719fa08bb485eaeb7102a1d9445192719b1f636026525ba8cc454d0`; `a-deb/R-standin-keyed-delta.jsonl` sha256 `7b9d1e83e494229a7456b34204e9adedcd5d2bdeadbb14c5cc1bb14ddffbbe72`; `a-deb/shots/R-page-watch.json` sha256 `1dd3541681f4600194a5a38c78d829715a58a1a6a1967d7c5e4ddc91efc30fe1` |
| S9a | kept-key row moved to plain http outside the boundary, open | `https_required`, key `readable`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `a-deb/shots/S9a-web.json` sha256 `a54180d9548c6b0b4ccfe9a22a74b92b4e074618d13075cf4c2ab7d739fcf579`; `a-deb/S9a-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| S9b | the same, closed | `https_required`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `a-deb/shots/S9b-web.json` sha256 `d3cd6ef9d3f3266b0b89d3a7fc21574d3ba214da01fef53ebe484fa00039d6fc`; `a-deb/S9b-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| S6a | a row allowed but not selected, open | `needs_consent`, key `readable`, key_stored true, answering none; pill 'Allowed, not selected' | 0 | `a-deb/shots/S6a-web.json` sha256 `41ea81a8829460ae9322f465d9057cc8e0396fc283287e40caebb686bb97bbd0`; `a-deb/S6a-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| S6b | the same, closed | `needs_consent`, key `inaccessible`, key_stored true, answering none; pill 'Allowed, not selected' | 0 | `a-deb/shots/S6b-web.json` sha256 `e97d6d4f40ac382849868d39e5156188665ffb45ae2d838fc16550158784b477`; `a-deb/S6b-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| S8b | blank re-Authorize with the store closed ('Save anyway') | `none`, key `readable`, key_stored true, answering this row; pill 'Selected'; 'Its saved key was kept.'; after unlock (R8) the kept key answers | 1 (key fp 98c0ef9f3b50) | `a-deb/shots/R8-auth-test-web.json` sha256 `c82af0062f8b72040534b092c8fc2e918f98437351586591cac96794d2ed799a`; `a-deb/R8-standin-keyed-delta.jsonl` sha256 `5c37b5b1aafa4d2c1ab91e62b65fd5330272294ffe19be82f9017ea44e74fe2c`; `a-deb/shots/S8b-reauth-2-save-anyway.txt` sha256 `2fa20e49572b6229e7745ca2b19a947088cf4469e598db23a7ea077271d681a2` |
| S8f | re-Authorize with 'Remove the key saved for this address and model' ticked | 'Its saved key was removed.'; row kept with key_stored false | — | `a-deb/shots/S8f-remove-2-save-anyway.txt` sha256 `e953cb7ebe2912ef3660bd4d0ec33b1af84d24825480ca100a36d301b50f7d7c`; `a-deb/shots/S8f-after-items.txt` sha256 `b7d4d3b7513797d230dcdc8754695015cfa92cd8613a022f48d726e102223dd8` |
| F1 | row naming OPENAI_API_KEY, app started without it | `key_missing`, key `missing`, key_stored false, answering none; pill 'Selected · key missing' | 0 | `a-deb/shots/F1-web.json` sha256 `5e5b8027ed82344c64f6f5eb2860e7e534055fadeca55e82fe2d5e2b5a3c3a1d`; `a-deb/F1-standin-env-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| CTL | control: keyed row, locked and cancelled | `key_inaccessible`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `a-deb/shots/CTL-web.json` sha256 `62dd1cfe841db7ae11c5603ef9c63e0015d90a313fc99cd5ae3b628f90558f8f`; `a-deb/CTL-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| FD-a | the row's encrypted key file removed (keyring item kept), locked and cancelled | `key_missing`, key `missing`, key_stored true, answering none; pill 'Selected · key missing' | 0 | `a-deb/shots/FDa-web.json` sha256 `dc872fd8035afb90478fe2291c1f53db5cf783e28e764deb0b1ad6bd2c2d52c4`; `a-deb/FDa-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `a-deb/shots/FDa-guard.txt` sha256 `69d9cef642c86c7aea7cbcd1016b4e0681c83bad3765efebce45b674cd643da2`; `a-deb/shots/FDa-launcher.json` sha256 `19c42e158d26303fcbddce5db1df6448db287fd984624aaef6d5c54bbe5bcf2b` |
| RFa | unlocked: the key is missing, not 'locked' | `key_missing`, key `missing`, key_stored true, answering none; pill 'Selected · key missing'; 'Enter the key again in Settings › Models' | 0 | `a-deb/shots/RFa-web.json` sha256 `a27ca1cf23e352fd2edac4759bde7a37387bb31787f5abbc00af743ab1ab7057`; `a-deb/RFa-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `a-deb/shots/RFa-models.txt` sha256 `dd88fab3698e58af8ca412b28c8879b1e2b796e369bebe238537898b997b98c9` |
| RFa2 | key typed again, Authorize | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 11 (key fp 98c0ef9f3b50) | `a-deb/shots/RFa2-web.json` sha256 `c7bd0b017ec5fe4d0342234e226ced5d73e68baa36159eaba6e8380fd52851c1`; `a-deb/RFa2-standin-keyed-delta.jsonl` sha256 `7d3a86d53f08f78b273a41e85fcaa5e2966ee7e5803a0c81d7664314ca5324ca` |
| FD-c | blank re-Authorize over the missing key ('Save anyway') | `none`, key `none_needed`, key_stored false, answering this row; pill 'Selected'; no 'Its saved key was kept' (there was none); the row now has no key | 9 (no key sent) | `a-deb/shots/FDc-web.json` sha256 `c5329182878c6b12a78c97b10ce7be3114531c01083c5bcb7c279cf4bd9748ab`; `a-deb/FDc-standin-keyed-delta.jsonl` sha256 `7631b15665a10ef63fc41ec1f9c5b19c75ea9cfdc2abfe64ed192f21910c0945`; `a-deb/shots/FDc-reauth-2-save-anyway.txt` sha256 `36fdbe912338a588ef9cadff74c1ae7702d354310d15b0114a8caa7c85de999a`; `a-deb/shots/FDc-after-items.txt` sha256 `d87fcf5dce2471dd1b18afe07d9f9c3a8e732f88c376a5449763a4b09b3053b0` |
| KM | control: the keyring item deleted (encrypted files kept) | `key_inaccessible`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `a-deb/shots/KM-web.json` sha256 `398e7c7cc8dac8468003200fe13dfdf02181e071a1c9b5a3013a1a96ac6027f8`; `a-deb/KM-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `a-deb/KM-setup.txt` sha256 `593b99dd3f51a539f6b84e2c5dbf3f37108d6ba41cd1eb86266d09bf379d0630` |
| FD-b | the key file removed with the store open, app restarted | `key_missing`, key `missing`, key_stored true, answering none; pill 'Selected · key missing' | 0 | `a-deb/shots/FDb-web.json` sha256 `82d9eeecad7ff39a1a7fe22d33d65ea9ea78230e8334841011cc3f74d93b7ba0`; `a-deb/FDb-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`; `a-deb/shots/FDb-guard.txt` sha256 `69d9cef642c86c7aea7cbcd1016b4e0681c83bad3765efebce45b674cd643da2` |
| RFb | the same, unlocked | `key_missing`, key `missing`, key_stored true, answering none; pill 'Selected · key missing' | 0 | `a-deb/shots/RFb-web.json` sha256 `6088b8639e830bf8137d2451cc11ab7454df68319e4c730a3ebd2e74a29faf9e`; `a-deb/RFb-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| RFb2 | key typed again, Authorize | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 11 (key fp 98c0ef9f3b50) | `a-deb/shots/RFb2-web.json` sha256 `7485a5df33b8fcf7aab11674b13a30edf2a8a6bb3fc405cf31f14dc1fc05d9ed`; `a-deb/RFb2-standin-keyed-delta.jsonl` sha256 `c07c09924773c8cbd48e95a5f89f0e8f6e31dd37241b772c9ed70bf4e20a094d` |
| U2 | upgraded; the 0.1.11 variable-named row (OPENAI_API_KEY), app started WITHOUT the variable | `key_missing`, key `missing`, key_stored false, answering none; pill 'Selected · key missing'; 'Selected · key missing … the variable OPENAI_API_KEY is not set for this app' | 0 | `a-deb-up/shots/U2-web.json` sha256 `53aa8c31721548bd5d942e87c5893c57d6e03d022b1bf9761b67a3d2f8108a1b`; `a-deb-up/U2-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| U1 | the same, started with the variable set | `none`, key `readable`, key_stored false, answering this row; pill 'Selected' | 9 (key fp 98c0ef9f3b50) | `a-deb-up/shots/U1-web.json` sha256 `abac95e6a7c4192e24578f7c587cf7d2b70816012e0d9634a325bb69590cad3b`; `a-deb-up/U1-standin-keyed-delta.jsonl` sha256 `dae0b3dfbe6568d1c3e76edaece778cd5ca99453c591bb390642186c1acfc039` |
| UK | a key typed in 0.1.12 Settings › Models, Authorize (test) | 'Authorized … Test: The model answered.' | 2 (key fp 98c0ef9f3b50) | `a-deb-up/UK-standin-keyed-delta.jsonl` sha256 `41e4d0c02582f39a65d42203d9d113a69235cfd9c03ce7b9762dbda3e9164f9b`; `a-deb-up/shots/UK-auth-a1-after-authorize.txt` sha256 `af1317e748cef85a1f404b6d1c09e154450d2db06984ba9a565428689f99261c` |
| U3 | keyring locked, unlock prompt cancelled | `key_inaccessible`, key `inaccessible`, key_stored true, answering none; pill 'Selected · cannot answer now' | 0 | `a-deb-up/shots/U3-web.json` sha256 `35c58486cc5a9289ff20ee86417744c336d99137d5378f97f1f1f74aba10effc`; `a-deb-up/U3-standin-keyed-delta.jsonl` sha256 `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| U-R | unlock, Start & open: the kept key, no re-entry (same row id as U3) | `none`, key `readable`, key_stored true, answering this row; pill 'Selected' | 9 (key fp 98c0ef9f3b50) | `a-deb-up/shots/UR-web.json` sha256 `99691b0e093ee0dc3d96df6f1022b215dec846bf710637302c52cb70a50be39f`; `a-deb-up/UR-standin-keyed-delta.jsonl` sha256 `2ba778ed1885943a8302a0c9c660e3562356adae8bf67f3c6d55a0aae41efb1a`; `a-deb-up/shots/UR-items.txt` sha256 `9d81a02e8cf7e41e8c92174a2b1dba7309aa2f059817211282becfcad44f98a9` |

Every status matches the 29e29c73 B8-01 confirmation: configured and available are kept apart ('Selected · cannot answer now' versus 'Selected · key missing' versus 'Allowed, not selected'); no state sends a request it should not (0 requests in every closed, missing, https-blocked and unselected state); recovery needs no re-entry when the key is only locked, and asks for the key again only when it is really missing. `fdguard.sh` printed 6/6 checks before every deletion. The sidecar carried 0 `OPENAI_API_KEY` entries in F1 (run log).

### Earlier Linux findings (20c9a0cf audit)

| ID | Item | On this installer |
|---|---|---|
| L-1 | launcher silent after a cancelled keyring prompt | fixed: the launcher home says "The app's credential store is not open …" / "Saved keys cannot be read now … Press Start & open again" |
| L-2 | 'opened in your browser' when the opener failed | not reproduced: with no session bus address, Firefox still opened (the default bus path), so 'opened in your browser' was true; 'Show its address' works |
| L-3 | raw UTC ISO times in Source health | still present (open below) |
| L-4 | removal leaves data and keyring item, unannounced | still present (open below) |
| L-5 | hosted key advice while a local server answers | fixed (WX-1 above) |
| L-6 | 'keychain' on Linux | fixed: no 'keychain' text on any surface |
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
| F-L1 (a row allowed but not selected reads 'Allowed, not selected', `needs_consent`) | present (S6a/S6b) |
| N-FD2 (launcher hint 'Leave it empty to keep the key already saved for this address and model') | present (launcher Model view) |
| WC-1 (by design) | as designed |
| WC-2 ('Test it there' in Sidekick's FD-a answer) | present |
| F1 (a row naming a variable, started without it: `key_missing`, 'the variable OPENAI_API_KEY is not set for this app') | present, truthful: see the B8-01 table |
| MI-13 analogue (quiet hours kept only in 0.1.11's page storage) | seen in the upgrade: quiet hours show '—' after the upgrade; 0.1.11 had lost them on its own restart already (section 4) |
| CO-9 ('it answers your questions' while the key cannot be read) | fixed: the keyed row reads '… selected in Settings › Models.' and, with the store closed, '… but it cannot answer now' |
| CO-10 (About component list: 'Projects UI bundle (agentic_os/projects_ui) 0.8.8' and the '… local macOS candidate …' note, on Linux) | present (About / Legal component list) |
| WF-1, O-1, O-2 | not applicable to Linux |
| Interactive views in the bytes but not reachable on the desktop | confirmed, not a finding (section 6) |

## 4. Journeys

- First start: H-1 above. A second launch from the menu raises the one window (1 process, 1 window). `a-deb/second-launch.txt` sha256 `e36800d7a57358524f772881d4296f72cd1937dae566dc7051869ccceac7f6a4`
- Model: Settings › Models › Look for a model server found "Ollama at http://127.0.0.1:11434"; a keyed address authorized with its test. The Security page names the Secret Service. `a-deb/shots/d10-local-detect.txt` sha256 `ac61d08f41354fae1583da8361647acb6ec999832ac91c2c4c258180e8365902`; `a-deb/shots/d11-keyed-authorized.txt` sha256 `ac61d08f41354fae1583da8361647acb6ec999832ac91c2c4c258180e8365902`; `a-deb/shots/d12-security.txt` sha256 `6e18ef2c627337dfcd97c3f53dc6586c029a3782cecee5af5d1803a91a2b3aa2`
- Documents and Sidekick: 'Added QA Notes: 1 indexed'; Sidekick answered citing "[1] plan.txt:1-3" with the Lisbon lines, and the quoted lines show under the citation with no click ('Show the passage' is open by default; a click folds it). `a-deb/shots/d13-folder.txt` sha256 `04a0a304f1da3ee02995887868eedd29b258e73ec97920c4a7deebc8da2b0f0e`; `a-deb/shots/d14-sidekick.txt` sha256 `5bd271080762a855c2d65c11e3e15ebdb69581d0da50caa3d380d7755b4e68db`; `a-deb/shots/n6-answer.txt` sha256 `f064d3c14a4b333a987d5ecefd5fc97f00b9d0202b9c88b7dc956637a6864899`
- Agent connected in the browser with apps.use, apps.install and apps.records.write; reminder at 15:30 local; quiet hours 22:00–07:00. `a-deb/shots/d15-agent.txt` sha256 `0a828bfe7eafd6f6050aee7d9a2ad50b9c3bad255a2a42636b870b8942c8671d`; `a-deb/shots/d16-reminder.txt` sha256 `533f2be98e0e279a59cbc87483dbc0c9b79b83ac766daed5d8af4cdd80eb1a14`; `a-deb/shots/d17-quiet.txt` sha256 `71b537682ff89092351c0b26b362ea0faff56cd0921959dc00139df6bf1f77bb`
- Restart (close the launcher window, relaunch, Start & open): agents, approvals, folders, reminder and quiet hours kept. `a-deb/shots/r1-agents.txt` sha256 `7f390ee87e1453d40d4c73225aa0fcd549d3ece60b7f47e574d2b535d9331bef`; `a-deb/shots/r1-notif.txt` sha256 `47645f4fccec17e00d2a587113f7d65055552f8d322831d9aa9110179c572158`; `a-deb/shots/r1-folders.txt` sha256 `d0c3da815d825e228a4a87487c333e26bb70bb8c5e45bd6a0499524034662226`
- Layouts at 1228, 768 and 500 px: no horizontal overflow; narrow launcher at 400 px: no overflow. `a-deb/shots/ly-mobile-approvals.txt` sha256 `1d8e85fade7030e6f319f2d35a6954eabab563994b8d992943a979946e92b136`; `a-deb/shots/kb0-narrow.png` sha256 `071ee84ab2d62f05c794555829f5b8460229e8f80bed92dd09c47ef0c85bb792`
- Keyboard pass on the launcher: Tab moves Check this device → Start & open → Stop with a solid 3 px focus outline; Enter activates the focused button. PASS. `a-deb/shots/kb3-tab3.png` sha256 `8391e7965c9f6d6eed830dc6f066f8f92a7be7f1e19d2a99dd4c42f221423d19`; `a-deb/shots/kb4-enter.png` sha256 `50cddeb65a951fab1088496321a310b876bc1165f85350144de7dfd053de423e`
- Error paths: wrong key "… did not answer like a model server: The server refused the key (HTTP 401). Check the key." (L-7); unknown model 404, stated clearly; a hosted address asks for the outside-the-boundary confirmation; server down: Test 'Did not answer', Sidekick "could not reach its model … No answer was made up". `a-deb/shots/e1-wrong-key.txt` sha256 `1cccc5c202dd7e607d899caa551ac63acd3ffb0dbf0b2c920fa84086f7c983e7`; `a-deb/shots/e2-unknown-model.txt` sha256 `530ca32ccdfd31f409e5799c5511b56b77c957300bd0c3059b1934ec390af163`; `a-deb/shots/e3-hosted.txt` sha256 `e493fe1892050c51288a5dd8ee757f3386010fab545f314d77f30b26c3ccf6da`; `a-deb/shots/d103-server-down-test.txt` sha256 `28bccac12f23014e5ffdd7c8ffdd8767f11b0e0c8b94dbc6810b90007d233745`; `a-deb/shots/d104-server-down-sidekick.txt` sha256 `de4c44bd4d33a6e9a518df9b8a255cfb23e663f38e8b9374ac7225c622d55e9e`
- Revoke deletes the row's encrypted key record; the key-check file and the keyring item stay (by design). `a-deb/shots/d106-revoked.txt` sha256 `2225adedbc827dbad9378d0173bcd139ff913e0b34135cab7f9c6784b88df1ff`; `a-deb/shots/RV-after-items.txt` sha256 `e41431b7f2d5751b478e90afacdcab81b9058e64f2156a9aa14cd37705a8abb0`
- No session bus (DBUS_SESSION_BUS_ADDRESS unset): the browser still opened; 'Show its address' works. `a-deb/shots/nb1-start-nobus.txt` sha256 `911974cc404c267267bfbe0cde7f5c0d4ae3115e5d09d941443d94f55a0923af`; `a-deb/shots/nb4-show-address.png` sha256 `baf547ca3a67181cc65bde9886cce0d605405708db7670a92d7cbe6e170c4410`
- Sweep of every sidebar section and tab (39 views): no error, alert or stuck loading. `a-deb/shots/S1-sweep.json` sha256 `f7d92618d7e3fdbaacba4b2ee9fd6d6c6a7ce6324fe4bb27c25b4f6d9df49345`
- Removal (apt purge): program files gone; data folders, agent token files and the keyring item remain (L-4). `a-deb/d-purge.txt` sha256 `7be793e311ce5081e00119976842baa46aaa59b9f1ed41c2c0e92a518f0e4514`
- Upgrade (apt upgrade over the 0.1.11 GA deb; `Agentic Apps R0-prime_0.1.11_arm64.deb` sha256 `4a92db8d4a24597e9e1894e32efb4ee659d265703f3ea6f0d21d6a34ed09d218` equals the digest published on the 0.1.11 GA release). 0.1.11 state made first: a folder place, a reminder 'tomorrow at 15:30', quiet hours, an agent `qa-agent-0111` with apps.use, apps.install and apps.records.write, and a keyed model row whose key is named by `OPENAI_API_KEY` (0.1.11 on Linux keeps no typed key: its Models page says the key is managed by the operator). `a-deb-up/u0111/model-egress-0111.json` sha256 `d11e80d27c7a82125f4578c4e1f8930f793368c6c8227cb7da85a2fb2caeb484`
- After the upgrade the reminder, the agent (with exactly its tools, section 5), the folder place and the model row are kept. The reminder 0.1.11 had misparsed as 09:00 UTC is kept with an honest note: "An earlier version of the app set this as 09:00 UTC. If you meant that hour on your own clock, mark it done and set it again." `a-deb-up/shots/u12-today.txt` sha256 `6c86eee4acadea6568556b7584efa647124016db9999bc34308d237a7df924af`; `a-deb-up/shots/u14-agents.txt` sha256 `a367ccfd56fd6cb9f6662ec8a25ffe8a492d4f7dc5a06932e63accac47b0e4db`; `a-deb-up/shots/u15-folders.txt` sha256 `e924b11a16fa117163a9abd95b57f2654cb73c06a8f0448140e6599c2817c538`; `a-deb-up/shots/u16-models.txt` sha256 `fd2968d78e4dad883293ef4c8755825e615ad0f9d3a4b7cb43d2a1b962f1981a`
- Quiet hours show '—' after the upgrade: 0.1.11 keeps them only in its page's storage, and the 0.1.11 app had itself been restarted (with the variable) before the upgrade, which already loses them (new port, new origin). Not a 0.1.12 loss; 0.1.12 keeps them across restarts (above). `a-deb-up/shots/u13-notif.txt` sha256 `83865f294afd2701c5d8b5c3f6effc374c601c23afcd10751f3ac83ef9b19ac3`
- The model statuses after the upgrade (U2, U1, UK, U3, U-R) are in the B8-01 table: true in each state; the kept key answers after unlocking with no re-entry.

## 5. Authority (both directions)

Agents: `qa-agent` (browser, apps.use + apps.install + apps.records.write) and `qa-launcher-agent` (launcher, read-only by design). Calls go through the app's own `/usr/bin/rails-mcp` helper with `common/mcp_call.py`; the helper reads the token file itself.

- Tool lists match the grants exactly; the launcher agent is offered only projects, missions and sources reads. `a-deb/m-list-qa-agent.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`; `a-deb/m-list-launcher-agent.txt` sha256 `bae9278afe43892da72d17723822add230ed01b1fb23bbb951c1fd65f5921a26`
- Proposal held for a person (apps.install authorizes only a proposal): `apps_request_install` returned pending; the review says "What approving does … It gives no agent any permission …" and "An agent needs these permissions to use it (installing grants none)"; Approve gave "Done and verified — Verified by reading it back yes — Record qa-visit-notes@1". `a-deb/m-propose.json` sha256 `7148436361f8711107311322ebed520ae0763acdcd4f5e6941ea5c26b1e81f93`; `a-deb/shots/au2-review.txt` sha256 `3381d3fae8cc036156740674ce31a6236cd72de956c1f01984a43f0892e472de`; `a-deb/shots/au3-approved.txt` sha256 `2b00d748bec752cf09a8089e0c811242c90f37cdae19b6b0022da28bc1777ccf`
- Inside a grant, no prompt: `apps_state_add` (apps.records.write) saved at once; Approvals shows "Nothing is waiting"; the app page shows "Visit on Monday at 10:00 — qa-agent". `a-deb/m-state-add.json` sha256 `72cb1c461cf9443b655d57e5948dcddd7e43cd4ce302ddc0c30849d1cdca5b38`; `a-deb/shots/au4-approvals-after-write.txt` sha256 `81393401d1c393f78804a01420522e6dea2f267802edb4caaff7e0b784c2e96a`; `a-deb/shots/au6-visit-notes.txt` sha256 `f1a9eb45d107694e2e355756007ee8e184a574cccdab46e9c7decf7006aa0fb7`
- Outside a grant, refused: qa-agent's `apps_state_list` and the launcher agent's `apps_request_install` return "… this agent is not offered that capability"; nothing reached Approvals. `a-deb/m-state-list-denied.json` sha256 `4d1c56ba2c61d14c44ff4cf11c147056fac15a5e65c37cb7b46cf64716951a61`; `a-deb/m-launcher-propose-denied.json` sha256 `cb2e7f1012c17ef0b45fc6b3a21fe3f8f247f513c138ae7f8d25f8288203e26e`; `a-deb/shots/au8-approvals-after-denied.txt` sha256 `81393401d1c393f78804a01420522e6dea2f267802edb4caaff7e0b784c2e96a`
- The agent created in 0.1.11 is offered exactly its granted tools after the upgrade. `a-deb-up/m-list-agent-0111-after-upgrade.txt` sha256 `4174356a8e0b8e3bd0b35258e5c870d3739b0edaee153a9d57cd771eb48648bd`
- Activity does not show the approval or the record write (L-16, below); the facts themselves are shown truthfully where they happened.

## 6. Interactive UI (v0.5.27) on the desktop edition

The interactive-view renderer ships in the served bundle (section 7), but on the desktop edition no path opens an interactive view: views come from a products registry (`AGENTIC_OS_PRODUCTS`), the desktop sidecar does not set one (its environment carries only `AGENTIC_OS_HANDOFF` among the app's variables), and with a valid session `/api/products` and `/api/products/interactive/…` answer 404. Per the known list this is not a finding, and these are not desktop features.

| Check | Result |
|---|---|
| Open an interactive view from Sidekick; scoped questions about a step, an assertion or selected evidence | not exercisable: no view source on the desktop edition |
| Persistence of views across restarts | not exercisable; native state persistence passes (section 4) |
| Navigation to evidence | native route: 0 clicks: the quoted lines show under the citation '[1] plan.txt:1-3' ('Show the passage' is open by default; one click folds it) |
| Layouts and accessibility | layouts and the launcher keyboard pass pass (section 4); the Linux harness runs no automated accessibility checker |
| Authority inside views | not exercisable; the app's authority paths behave correctly in both directions (section 5) |

## 7. Packaging matrix (from the installed bytes)

The frozen sidecar archive was read with PyInstaller's own archive reader on the controlling machine; served files were fetched from the running app; routes were fetched in the signed-in page.

| Component or capability | Status | Evidence |
|---|---|---|
| Projects UI bundle v0.5.27+12d43f51 | shipped | frozen `agentic_os/projects_ui/`: `assets/index-BFJulWVC.js` `0097f5e7c89bcb63740f1bc4ac82189b8e7ed04e391223f4f47277a880f49a9c` (613474 bytes), `assets/index-COFW0FN6.css` `4d682649…`, `assets/mockDashboards-*.js` `6959df5e…`, `index.html` `069f2c3b…`, `.pinned-sha256` `e7595bb9…`, equal on all four Linux installers; the running app serves the same JS (`a-deb/pm-served-assets.txt` sha256 `a69381fc51838f74b69813188c67295aa534746f25b8e5a4b2863ee67d77694b`); About pin `v0.5.27+12d43f51` |
| Interactive components in the served bundle | shipped (inert) | the app chunk contains `aos.interactive-view/v1` (2), `/api/products/interactive/` (1), `interactive_view` (10) |
| Interactive-view endpoints (`agentic_os.products.routes`, `agentic_os.products.interactive`) | present, not mounted | mounted by `agentic_os.projects_api` only with a products registry, which the desktop sidecar does not set; `/api/products*` answer 404 with a session (`a-deb/pm-routes-session.txt` sha256 `c45a74488829371fb25b3a7356b9a1cdba42a739aad4178cc781a3fa13d623f2`; `a-deb/pm-sidecar-env-names.txt` sha256 `9d2b1a609de9460687b82abc08dd9d3f927819a0c6ede26e17e9b78f6ab9429f`) |
| Scoped Sidekick review turns (`review_turns`) | present, not mounted | served only under the products routes |
| Durable investigations / Mission discovery (`agentic_os.mission.api`, `sentinel_ids`; `mission.security_timeline`) | in the archive, not served on the desktop | `/missions*` are not app routes (401 at the session gate) |
| App definition capabilities (`app_definition_capabilities`) | shipped | used by the Applications approvals (section 5) |
| UI data source | sample | `/api/ui-config` reports `data_source` `sample` (`a-deb/pm-ui-config.txt` sha256 `e4521944b354beb7dacf960cba7e76575f6bff03c5f09f38f26181fa2bdacff5`) |
| Edition boundaries | kept | no server-only route is served on the desktop |

## 8. Findings

No Blocker and no Major.

| ID | Severity | Status | Finding | Evidence |
|---|---|---|---|---|
| L-3 | minor | open | Source health shows times in raw UTC ISO-8601 (for example '2026-12-31T23:39:53+00:00'), not the user's zone | a-deb/shots/h3-sources-health.txt sha256 fc7eea38bb7730e93d1c5ba49836cd96b73036f97b4530a94d83643094c4ce4f |
| L-4 | minor | open | Removing the app leaves all user data, agent token files and the keyring item, and nothing in the app says so (the Retention text says they are deleted with the app's data) | a-deb/d-purge.txt sha256 7be793e311ce5081e00119976842baa46aaa59b9f1ed41c2c0e92a518f0e4514<br>a-deb-up/d-purge.txt sha256 3a0ed33c72b9ba9644afe28ecfafd0deadfaa8981b07f4580475da2b35405895 |
| L-7 | cosmetic | open | A refused key (HTTP 401) is still framed as 'The address did not answer like a model server: The server refused the key (HTTP 401). Check the key.' | a-deb/shots/e1-wrong-key.txt sha256 1cccc5c202dd7e607d899caa551ac63acd3ffb0dbf0b2c920fa84086f7c983e7 |
| L-8 | cosmetic | open | Search box shows the macOS shortcut hint (⌘K) on Linux | a-deb/shots/S1-00-today.txt sha256 f9ad273bac0fff06c252a1fa124f8a16578890d2c4a39a5004329a53b61bb157 |
| L-9 | cosmetic | open | 'N of 4 left' (for example '4 of 4 left', '2 of 4 left') above five numbered setup steps | a-deb/shots/S1-00-today.txt sha256 f9ad273bac0fff06c252a1fa124f8a16578890d2c4a39a5004329a53b61bb157 |
| L-10 | cosmetic | open | Launcher line 'Release, release line r0-prime.' | a-deb/shots/c01-check-device-fresh.png sha256 8dfc103d8f1487e45d2683e1df4dbcd14ee4f419b814974d9bb79971b525cb52 |
| L-11 | cosmetic | open | About / Legal: '451 components listed' versus '455 of 455 entries', and the shipped Licenses/NOTICES_MISSING.md cites an internal repository path (packaging/DECISIONS-REQUIRED.md) | a-deb/shots/ab1-about.txt sha256 6acbf0d31fe0bf2b1ebadfab20ff19d1cbe73143eefbf8c163468416f3c26241 |
| L-12 | cosmetic | open | Other product names: keyring item 'rAIls Apps credential store key', launcher check header 'ReDevOps — device readiness' | a-deb/shots/c01-check-device-fresh.png sha256 8dfc103d8f1487e45d2683e1df4dbcd14ee4f419b814974d9bb79971b525cb52<br>a-deb/d-purge.txt sha256 7be793e311ce5081e00119976842baa46aaa59b9f1ed41c2c0e92a518f0e4514 |
| L-13 | minor | open | After the app quits, its open page shows contradictory banners: 'This page keeps trying and refreshes by itself when the app answers again' and 'this page cannot reconnect on its own' (as DMG MI-2) | a-deb/shots/c1-after-close.txt sha256 3de7b2be964ac2c9d3e1c7b9e4b2125c1592223e29340d96ab3fa35f81a6f7ba |
| L-14 | minor | open | Launcher AI agents list prefixes every agent's grants with 'May read:', also for write and install grants ('May read: apps.use, apps.install, apps.records.write'); the grant names are exact and the browser Agents page describes each truthfully | a-deb/shots/wx2-agents-view.txt sha256 b96dd95ae5d4884ee48a232bbc157cac87a2f3e7c0efbd07a08a976cbaae5cbb |
| L-16 | minor | open | Activity says 'Nothing has happened here yet. Missions, approvals and connected apps record what they do here.' after an approved install ('Done and verified') and an agent's record write; the approval and the record are shown truthfully on Approvals and on the application's page (also so at 20c9a0cf, not reported then) | a-deb/shots/au7-activity.txt sha256 39581bca1fff81ce8c55d3acb691c02740d3042939f802a01332f6055ea95c80<br>a-deb/shots/au3-approved.txt sha256 2b00d748bec752cf09a8089e0c811242c90f37cdae19b6b0022da28bc1777ccf<br>a-deb/shots/au6-visit-notes.txt sha256 f1a9eb45d107694e2e355756007ee8e184a574cccdab46e9c7decf7006aa0fb7 |

New in this audit: L-16 (also so at 20c9a0cf, not reported then). Fixed since 20c9a0cf: L-1, L-5, L-6; L-2 not reproduced.

## 9. Harness defects

Not counted as findings.

| ID | What | Handling |
|---|---|---|
| H-1 | kb.sh sent keys with `xdotool key --window`; WebKitGTK ignores such synthetic events, so focus stayed on the page body | focused the window with `xdotool windowactivate` and sent plain keys; keyboard pass rerun and passed |
| H-2 | the 0.1.11 GA app on Linux takes no typed key ('Managed by the operator'), so the auditor's typed-key step for 0.1.11 failed | gave 0.1.11 a row whose key is named by OPENAI_API_KEY (as the B8-01 upgrade check did) |
| H-3 | the 0.1.11 GA launcher could not open its file:// launch page in snap Firefox (a property of the old version) | opened a copy of the launch page in the same browser to sign in to 0.1.11; the copy was deleted |
| H-4 | au-after.py could not click the 'Visit notes' application tile | reran with au-app.py, which opens the application by its route |

## 10. Not covered

- Interactive views: not exercisable on the desktop edition (section 6).
- Automated accessibility checking: the Linux harness has none; a keyboard pass was done on the launcher.
- Real hosted model providers and real accounts: stand-ins only, by the harness rules.
- Wayland and GNOME Shell sessions: the session is XFCE on Xvfb (X11).
- The snap packages: outside this audit's scope (the precedent covered the deb and AppImage files only).

