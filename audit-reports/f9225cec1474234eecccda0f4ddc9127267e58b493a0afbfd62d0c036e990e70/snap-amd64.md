# Snap real-build UI audit, desktop 0.1.12 (snap `railsapps`), freeze 29e29c73

Auditor: an independent agent (Claude). Date: 2027-01-02. Evidence root: this folder. Screenshots and raw evidence stay here and are not committed.
Owner rulings 2027-01-02: SN-1 is Minor (KNOWN, open; Major by the false-credential-statement rule, ruled Minor by the owner), and SN-5 is Minor (KNOWN, open; Major by the false-status rule, ruled Minor by the owner; listed for both architectures, same code). The 0.1.12 snap release proceeds. The records were written after these rulings.

## Verdicts

| Installer | sha256 | Verdict | Open findings |
|---|---|---|---|
| railsapps_0.1.12_arm64.snap | `164df559a1a9661147433a74c4b97372b44fac50d0388b6e9eaf3589cfa17358` | **PASS: no Blocker, no open Major** (SN-1 and SN-5 ruled Minor by the owner, 2027-01-02). SNAP-D1 not reproduced; SNAP-B1, SNAP-B2 and SNAP-M1 are fixed in these bytes | 7 Minor (SN-1, SN-5 ruled), 6 Cosmetic |
| railsapps_0.1.12_amd64.snap | `f9225cec1474234eecccda0f4ddc9127267e58b493a0afbfd62d0c036e990e70` | **PASS: no Blocker, no open Major** (SN-5, seen on amd64, and SN-1 ruled Minor by the owner, 2027-01-02). Local emulated pass plus GitHub-hosted runner pass (run 53280847988) | 7 Minor (SN-1, SN-5 ruled), 6 Cosmetic |

Bytes: snap-railsapps run 53044297311 (build_only, `release_state=release`, tag 0.1.12), built at `29e29c73fc8e2941f107db9954f6d668b0a6640e` (tree `2734f86c…`). Every copy's sha256 was checked before use, on the controlling machine and again inside the VM. About in the installed arm64 snap shows: release / distribution / linux-arm64 / commit 29e29c73 / tree 2734f86c / not dirty / UI bundle index-BFJulWVC.js.
Upgrade source: Store `latest/stable` 0.1.11 rev 10 (arm64), sha256 `00134280fc6f7fd2d54fdaadc47b184916e0de396c0ead65b33f17b471a93db4`, the same bytes as the earlier snap audit. The Store's stable, candidate and beta channels are all 0.1.11 rev 10; edge is closed.

Related qualification of the same arm64 bytes (cited, not repeated here):
- OS-store checks 8.1, 8.2, 8.3, 9.1, 9.2 and 10.1 all PASS: `journeys/linux-snap-29e29c73-os-store/os-store-record.json` sha256 `a9376f62c3647e465dd3a0c48465b91e56569bd5e3630cf5822f1142bd810d69`.
- Integrated journey linux-snap: 30/30, qualifying: `journeys/linux-snap-29e29c73-isjsnap/journey.json` sha256 `d42e380feec71c034abec15d3d9bdaae71a86a9522653457a6775f7ff32de71b`. Repo and harness are both the clean checkout at 7390495e, so the record binds the sha256 but not the commit.

## Environment (arm64)

- VM: Lima `isj-snap` (vz, aarch64), Ubuntu 24.04. snapd from the Store.
- Session: ui_audit `linux/session.sh` (Xvfb :1, systemd user bus, the real gnome-keyring login collection unlocked as at login, XFCE). Snap Firefox is the default browser. xdg-desktop-portal and xdg-desktop-portal-gtk are installed.
- The snap is installed `--dangerous`: it is a local file, so it gets revision x1, and interfaces connect as the Store's snap declaration would allow. Plugs after install: `removable-media` and `docker` not connected (manual), and no `password-manager-service` plug (by design, owner ruling "8.3 A").
- Drivers:
  - The launcher is driven by tauri-driver/WebKitWebDriver (`b801/lw.py`, started with `GIO_USE_PROXY_RESOLVER=dummy`, which the harness needs) and, for the first start, by the mouse.
  - The page is driven by geckodriver attached to the Firefox the app opened (`MOZ_MARIONETTE=1` in the D-Bus/systemd activation environment, because a strict snap opens the browser through `snapctl user-open` → snapd userd).
- Models are local stand-ins only (ui_audit `common/standin_model.py`): 18443/18444/18445 keyed, 11434/18446 keyless. One dummy key made inside the VM, fingerprint `53c9bc180aa2`.

## What was checked (arm64), and the result

| Area | Result | Evidence (vm-out/…, sha256 prefix) |
|---|---|---|
| SNAP-D1: window render under strict confinement | **Not reproduced.** Window painted: 1193 distinct colours in the launcher region. The agentic-r0prime, WebKitNetworkProcess and WebKitWebProcess processes are all labelled `snap.railsapps.railsapps (enforce)` | a-snap/f1-first-start.txt `b722a54e…`, shots/f1-L0-window-launcher.png |
| First Start & open (mouse, menu entry) | Snap Firefox opened `http://127.0.0.1:PORT/` 4 s after the press. The launcher says "Running at … — opened in your browser." (SNAP-B1 fixed) | a-snap/f1b-press.txt `584169b6…` |
| Sign-in on the strict snap | By design (docs/LOCAL_API_SECURITY.md 4.3) the page is not signed in by itself. It shows a code, and the launcher says "1 browser page is waiting to be signed in". Typing the code into the launcher's field signs the page in. See SN-2 for the page text | a-snap/f1d-devsign.txt `bd4e44ad…`, shots/f1-page.txt `b68fc865…` |
| Models | Local detect found the 11434 stand-in. Keyed model authorized, test answered, "Key: saved". Caution shows the snap's key-file words. 401 / unknown model / hosted-https paths checked | a-snap/shots/a10…a11, e1–e3 |
| Credential store | Real store for the strict snap = the key file, by design: 32 bytes, 0600, in SNAP_USER_DATA, marker `key-file`. One encrypted record plus key-check (0600/0700). 0 keyring items with the app's attributes (keyring unlocked). Security › Keys and passwords says so truthfully ("1 kept"). After restart the key is readable with no re-entry | a-snap/shots/a12-security.txt `4da7e25b…`, k1-after-restart-items.txt `e2567580…` |
| Folders / portal | Launcher "Choose folder…" opened the portal chooser ("Choose the folders of documents the app may read"). Result: "Added 1 folder", "Readable." Add source with the disk path: "Added QA Notes: 1 indexed · 0 skipped". Sidekick quoted plan.txt lines 1–3 (SNAP-B2 fixed). A typed home folder without a grant is refused with the true snap explanation. See SN-3 | a-snap/shots/g1–g7, a13, a14 `93502365…`, r1-folders.txt `7fea5cba…` |
| USB (removable-media) | Unconnected: refused with the exact `snap connect railsapps:removable-media` remedy or the Folders route; Sidekick honestly found no passage. After `snap connect`: Healthy, 1 indexed, quoted | a-snap/shots/u1-usb-unconnected-add.txt `308db0e4…`, usb-connect.txt `7cfa33e3…` |
| Check this device | Docker interface not connected: says so, with `sudo snap connect railsapps:docker` (SNAP-m2 fixed). llm row true | a-snap/shots/r1-check.txt `eafb8511…` |
| Apps view (launcher) | "This snap cannot start the business apps: it needs permission to use Docker…" (SNAP-m3 improved) | a-snap/shots/r1-apps |
| Agents / MCP from outside confinement | `/snap/railsapps/current/usr/bin/rails-mcp` lists 6 apps tools. apps_request_install → review → Approve → "Done and verified", read-back installed. The settings name the stable `~/snap/railsapps/current/…` token path | a-snap/m-list.txt, m-propose.json `e5a03f99…`, shots/au1–au3 |
| Close and restart | Closing the window quits (0 processes). After restart these are kept: reminder, quiet hours 22:00/07:00, agent, both folder places remembered (confirmed again at start, by design), model key saved and readable | a-snap/close1.txt, r2-devsign.txt, shots/r2-* |
| Page after the app quits | One consistent banner ("…this page cannot reconnect on its own"). L-13 not reproduced | a-snap/shots/c1-page-after-close.txt `88a11ebf…` |
| Upgrade 0.1.11 rev 10 → 0.1.12 (state kept) | See the table below | u-snap/… |
| Uninstall (default `snap remove`) | User data, desktop entry and processes gone; 0 keyring items. snapd keeps an automatic snapshot (set 2, 402 kB, holds the key file and encrypted keys) and the document portal keeps the folder permission. See SN-4 | a-snap/uninstall-d1.txt `7dcc60de…` |
| Uninstall (`snap remove --purge`, after the upgrade pass) | No snapshot; `~/snap/railsapps` and `/var/snap/railsapps` gone; 0 entries, 0 processes, 0 keyring items. The "files named for the app" search found only the auditor's own harness and journey files (`~/isj/repo`, `~/snapaudit/dl`) | u-snap/purge.txt `acfa5bf3…` |

### Upgrade from the Store's 0.1.11 (rev 10) to 0.1.12 (x1), arm64

State made in 0.1.11:
- a model row whose key is read from `OPENAI_API_KEY` (0.1.11 on Linux takes no typed key);
- a reminder ("tomorrow at 15:30");
- quiet hours 22:00/07:00;
- agent qa-agent-0111, with the node-bridge settings 0.1.11 writes under the revision folder `~/snap/railsapps/10/…`;
- a pending install proposal from that agent.

| Check after `snap install --dangerous` over rev 10 | Result | Evidence |
|---|---|---|
| Start without the variable (U2) | True status everywhere: web `key_missing`, "Selected · key missing"; launcher Model and Check this device say "the variable OPENAI_API_KEY is not set for this app". The sidecar has 0 OPENAI_API_KEY entries | u-snap/U2-cap.txt `a2940b03…` |
| Reminder | Kept, with a true note about the time: "An earlier version of the app set this as 09:00 UTC…" | u-snap/u-kept.txt `4d791726…` |
| Quiet hours | Not kept ("—"). **Expected, not a 0.1.12 finding:** 0.1.11 never stored them (SNAP-m4: in memory only). 0.1.12 keeps them across restart (see the clean-install pass) | u-kept.txt |
| Agent with the old settings (SNAP-M1) | The old node bridge answers "the rAIls app is not running on this machine". The Agents page no longer says "Connected": it says **"Needs new settings"** and gives the reason (the settings point to revision 10's folder) and the new settings with the stable path. With those settings, 0.1.12's helper sees the inherited request and the page says "Connected · last reached the app …" (SNAP-M1 fixed) | u-snap/m-old-status.json `614b4019…`, m-new-status.json `0a542209…`, up2-agents-approve.txt `e31507a0…` |
| Inherited approval | The first Approve shows "approve it again: this request was made before the app was updated…" (SNAP-c4, by design). The second Approve: "Done and verified"; Visit notes 0111 installed | u-snap/up3-approve2.txt `a2701f2c…` |
| Variable set (U1) | Readable, "Selected", answering; "which is set for this app" | u-snap/U1-cap.txt `2ab45cac…` |
| Typed key in 0.1.12 (UK), then restart without the variable (UR) | Saved in the key-file store (record .enc, key_stored true). After restart: readable and answering, no re-entry; key-file words true | u-snap/UK-auth.txt, UR-cap.txt `a82d6e8b…` |
| Activity | Still "Nothing has happened here yet…" after the approval (L-16) | shots/up3-activity |

## Findings

| ID | Class | Finding | arm64 | amd64 |
|---|---|---|---|---|
| **SN-1** | Minor — KNOWN (owner ruling 2027-01-02; Major by the false-credential-statement rule, ruled Minor by the owner) | On the strict snap the credential store is the key file, never the keyring, but three recovery messages name the keyring as the cause and the remedy. All three are false credential statements with a wrong remedy. (1) Key file replaced while saved keys exist (10.1): "The keys saved in this app were locked with a different key than the one your desktop's keyring gave the app now… If the app's item in your keyring was replaced or removed, restore it and start the app again." (2) Key file replaced with no saved key left: "The key your desktop's keyring gave the app is not the one its credential store was set up with… a new store is set up with the key from your desktop's keyring." (3) Store not open (9.2): "…if this stays, your desktop's keyring did not give the app its key." The real fix is to restore the key file (or start again). Cause: `agentic_os/desktop_credentials.py` at 29e29c73 — `unavailable_words` (l.176–180), `key_mismatch_words` (l.221–224) and `KEY_LOST_NOTHING_SAVED` (l.235–237) use `store_name()`/`store_item()` with no `snap_confined()` branch (only `unavailable_remedy` has one, l.205–215). The launcher's `credentials_key.rs:349` `STORE_ITEM` is fixed to "the app's item in your keyring". Reached only after the key file is replaced, removed or unreadable. Linux key-file mode on deb/AppImage (no Secret Service) probably shows the same words; not checked here. At d4588f2f the same places said "your computer's keychain" and were not flagged | open (os-store 10.1-saved-transcript.txt `667c793d…`, 10.1-nosaved-transcript.txt `d596d4f7…`, 9.2-transcript.txt `b297703c…`; launcher Model view, Start & open output and web) | same source; not exercised on amd64 |
| SN-2 | Minor (new) | The not-signed-in page says "Ask the Agentic Apps R0-prime window to sign it in with the button below, or go back to that window and press "Start & open"". Once the page has asked (the state the page Start & open opens is in), the button is gone and the code is shown in its place, but the text still points to "the button below" (a page that has not asked yet does show the button "Ask the app window to sign this page in": seen on the amd64 runner). On the strict snap Start & open only opens another page that needs a code. The working route (type the code shown into the window, press "Sign in") is the next paragraph | open (a-snap/shots/f1-page.txt `b68fc865…`) | cited from arm64 (same UI bundle) |
| SN-3 | Minor (new) | After a folder is chosen through the portal, the launcher's Folders view lists it only as `/run/user/501/doc/73008234/QA Notes`. Its own text says to enter "the folder's path on your disk… (not a path under /run/user)" in Add source, so the one path shown is the one that must not be used, and the disk path is not shown | open (a-snap/shots/g7-folders-launcher.png `eee4c379…`, r1-folders.txt `7fea5cba…`) | — |
| SN-4 | Minor (L-4 class) | Settings › Retention says "Everything Agentic Apps keeps is in its own storage… Nothing is kept anywhere else" and that approval records "are deleted with the app's data". A default `snap remove` keeps a snapd snapshot for 31 days (key file and encrypted keys included), and the desktop keeps the folder permission (which the Folders view does say). Neither the Retention text nor anything else in the app mentions the snapshot or `--purge` | open (a-snap/uninstall-d1.txt `7dcc60de…`, shots/ret1.txt `673ee095…`) | cited from arm64 (same text; amd64 was purged, no default remove) |
| L-7 / SNAP-c5 | Cosmetic | A refused key (HTTP 401) is still framed as "The address did not answer like a model server: The server refused the key (HTTP 401)…" | open (a-snap/shots/e1-wrong-key.txt `7e34b15a…`) | — |
| L-8 / SNAP-c2 | Cosmetic | "⌘K" search hint on Linux | open | — |
| L-9 / SNAP-c1 | Cosmetic | "N of 4 left" above five numbered setup steps | open | — |
| L-10 | Cosmetic | Launcher line "Release, release line r0-prime." | open | — |
| L-12 | Cosmetic | Other product names: page title "Today · ReDevOps" before sign-in; launcher check header "ReDevOps — device readiness"; the Folders view in the page says "let Projects read it" | open | — |
| SNAP-c6 | Cosmetic | 127.0.0.1 labelled "Inside your network" | open | — |
| L-14 | Minor | The launcher's AI agents list says "May read: apps.use, apps.install, apps.records.write" | open (a-snap/shots/r1-agents.txt `98faef3e…`) | — |
| L-16 | Minor (owner ruling 2027-01-01: Minor + release note) | Activity says "Nothing has happened here yet…" after an approved install ("Done and verified") | open (a-snap/shots/l16-activity.txt `5ea24e3e…`; u-snap/shots/up3-activity) | — |
| **SN-5** | Minor — KNOWN (owner ruling 2027-01-02; Major by the false-status rule, ruled Minor by the owner) | After the upgrade from 0.1.11, an agent whose client already uses the new settings is shown, in a later run of the app, as needing new settings: the launcher's AI agents view says "Its client's settings no longer lead to this app. Open the app, then Connections, Agents, to copy its new settings." (and the web page "Needs new settings… so the client says the app is not running") until the agent reaches that run again. Cause (local_agents.py at 29e29c73, `_health` and `agents_listing`): the new settings are kept only when an in-app Agents listing runs while the agent is seen in the same run; the launcher's view (a separate process) does not keep them, and the web Agents page does not refetch on in-app navigation (run 53280847988: still "Needs new settings" seconds after the agent reached the app; diagnostic run 53282871380: after a page reload, "Connected" and the settings kept). On arm64 the Agents page happened to be loaded fresh right after the agent reached the app, so it was not hit; the code is the same | cited (same code; not hit in the arm64 sequence) | open (runner run 53280847988 views.txt `da9a0f3c…`, shots/up2-agents-after.txt `8da63df9…`; run 53282871380 agdiag.txt `21578c17…`) |

"—" means not observed on amd64; those findings are cited from arm64 (same source, same UI bundle). Runner evidence is in `vm-out/g-snap-run2/` (run 53280847988) unless another run is named.

Fixed or not reproduced in these bytes (checked on arm64): SNAP-D1 (not reproduced), SNAP-B1, SNAP-B2, SNAP-M1, SNAP-M2 (the Security screen names the key file truthfully), SNAP-m1 (the caution names the snap's key file, not "no keyring service"), SNAP-m2, SNAP-m3 (improved: the Apps view explains the missing Docker permission), SNAP-m4 (kept across restart in 0.1.12), L-13 (not reproduced).
By design, not findings: device-code sign-in on the strict snap (4.3); folder places are remembered but confirmed again at each start; an approval inherited from 0.1.11 needs two Approve clicks (SNAP-c4); quiet hours from 0.1.11 are not carried over (0.1.11 never stored them).
Not checked in this audit: SNAP-c7 (Store listing text, the owner's publication step); L-3 (Source health time format); a VM reboot for portal-permission persistence.

## amd64

A **reduced** pass, run locally on the x86_64 VM `qa-linux-amd64` (qemu, full-system emulation of x86_64 on the arm64 host, Ubuntu 24.04.5). The VM has no tauri-driver, so the launcher was driven by the mouse only, and the launcher-only checks (About, Check this device, Model, Agents, Apps views) are cited from arm64. The dummy key was made in the VM (fingerprint `a89fd4a597e9`). Evidence: `vm-out/x-snap/` (95 files; `amd-steps.txt` `9dde7e72…`).

| Check (amd64, f9225cec) | Result | Evidence |
|---|---|---|
| Install `--dangerous`, interfaces | x1; base core24, gnome-46-2404, mesa-2404; `docker` and `removable-media` not connected; no password-manager plug | install.txt `ce67a6cf…` |
| SNAP-D1 window render | **Not reproduced**: window listed 23 s after the menu entry; launcher region painted (1193 distinct colours; screenshot shows the full launcher). agentic-r0prime, WebKitNetworkProcess and WebKitWebProcess all `snap.railsapps.railsapps (enforce)` | amd-steps.txt, shots/x1-L0-window-launcher.png `9bada395…` |
| First Start & open (mouse, once) | Snap Firefox window 40 s after the press (emulated) on "Today · ReDevOps", the sign-in page; Marionette up at 40 s | amd-steps.txt |
| Device-code sign-in (mouse + typed code) | Signed in ("Today · Agentic Apps") | x2-devsign.txt `9968a827…` |
| Typed key, key-file store | "Authorized … Test: The model answered. Key: saved." The caution gives the snap key-file words. Key file 32 bytes with marker `key-file`, one .enc record plus key-check, all 0600. Web status readable / Selected / answering. Security › Keys and passwords names the key file truthfully | shots/XK-items.txt `72cf7478…`, X1-web.json `3359efc4…`, x3-security.txt `75377ca2…` |
| Close = quit; restart | 0 app processes 1 s after closing the window. After restart, Start & open and sign-in: the same key record, still readable and answering, no re-entry | x4-devsign.txt `e2866333…`, X2-web.json `c120991f…` |
| Purge | `snap remove --purge`: no snapshot, no `~/snap/railsapps`, no `/var/snap/railsapps`, 0 desktop entries, 0 processes, 0 keyring items. Files named for the app elsewhere in the home folder (`~/.local/share/io.redevops.agentic-apps*`, `~/.local/state/…`, `~/.cache/…`, `~/Applications/AgenticApps.AppImage`, `~/qa/pkg/*`) are dated 2026-12-23: earlier deb/AppImage work on this base VM. No file there is newer than today 12:00, and a strict snap cannot write there | purge.txt `b111d8a5…` |

Not done in the local emulated pass: Folders/portal, USB, MCP, the launcher views, the model error paths, the upgrade from 0.1.11 (amd64 rev 9) and the default (non-purge) remove. They were then run on a GitHub-hosted runner:

### amd64 on a GitHub-hosted ubuntu-24.04 runner (x86_64)

- Scratch branch `scratch/snap-amd64-audit-29e29c73` (from origin/main ea27a2bf; workflow file only, `.github/workflows/scratch-snap-amd64-audit.yml`; pushes printed no bypass; deleted afterwards). Trigger: push.
- Runs:
  - 53279401216 (run 1): harness failures only (H-12, H-13); its launcher-side results agree with run 2. Evidence: `vm-out/g-snap-run1/`.
  - **53280847988 (run 2, the cited pass)**: evidence in `vm-out/g-snap-run2/` (277 files; SHA256SUMS written on the runner by evidence_index.py with the dummy key and the agent token file as secret files: no leak; 0 agent-token-shaped strings; device codes redacted on the runner, 0 left).
  - 53282871380 (run 3): a diagnostic of the Agents status only (SN-5). Evidence: `vm-out/g-snap-run3/`.
- Environment: runner image ubuntu24 20261129.29.1, Ubuntu 24.04.5, x86_64, snapd 2.78, the runner's Firefox 161 (not a snap) as the default browser with Marionette, XFCE on Xvfb with gnome-keyring, tauri-driver + WebKitWebDriver. Harness: packaging/acceptance/ui_audit at a911101d plus the auditor's scripts embedded in the workflow (bundle sha256 `133dca36…` in run 2; file list and hashes in `harness-sha256.txt` of each run and `local/runner-bundle-files-sha256.txt`). The snap was taken from run 53044297311's artifact snap-amd64 and checked on the runner: `railsapps_0.1.12_amd64.snap: OK` (f9225cec…).

| Check (amd64, runner run 2) | Result | Evidence (g-snap-run2/…) |
|---|---|---|
| Upgrade source | Store latest/stable 0.1.11 **rev 9** (stable, candidate and beta are rev 9; edge closed); file sha256 `4e79af9801f8176457b68b6d4e04372d8b656f3a4aa61ead348bade03d787213` | steps.txt `277489ee…` |
| State made in 0.1.11 | variable-named model (OPENAI_API_KEY), reminder, quiet hours 22:00/07:00, agent qa-agent-0111 (settings under `~/snap/railsapps/9/…`), a pending proposal from that agent through the 0.1.11 node bridge | steps.txt, u0111/ |
| 0.1.12 over rev 9, first start without the variable (U2) | True status everywhere: `key_missing`, "Selected · key missing", "the variable OPENAI_API_KEY is not set for this app"; the sidecar has 0 OPENAI_API_KEY entries | U2-cap.txt `13dd6c3c…` |
| Kept across the upgrade | Reminder kept (runner clock is UTC, so no time-zone note is needed: "Reminder for Sun 3 Jan, 09:00."); quiet hours not carried over (0.1.11 never stored them: expected); the model row kept | u-kept.txt `5acfb903…` |
| The 0.1.11 agent (SNAP-M1) | Old bridge: "the rAIls app is not running on this machine". The page says "Needs new settings" with the reason (revision 9's folder) and the new settings. With 0.1.12's helper and the stable path: 6 tools listed, the inherited request seen. See SN-5 for the status after that | m-old-status.json `614b4019…`, m-new-status.json `86070c25…` |
| Inherited approval | First Approve: "approve it again: this request was made before the app was updated…" (SNAP-c4); second: "Done and verified"; Visit notes 0111 installed | shots/up3-approve1.txt `fba771e9…` |
| MCP from outside confinement (0.1.12) | New proposal through `/snap/railsapps/current/usr/bin/rails-mcp`; approved once: "Done and verified"; Visit notes installed | m-p012.json `642a50f5…`, shots/ap12-approve0.txt `a2458b3e…` |
| Variable set (U1) / typed key (UK) / restart without the variable (UR) | U1 readable and answering ("which is set for this app"); UK "Key: saved" into the key-file store (key file, marker key-file, one .enc, key-check, 0600; 0 keyring items); UR readable and answering, no re-entry, key-file words true | U1-cap.txt `01b63dff…`, UR-cap.txt `a1f317b6…` |
| Launcher views | About: 0.1.12, Release, linux-x86-64, commit 29e29c73. Check this device: docker interface not connected, with `sudo snap connect railsapps:docker`; llm true. Model, AI agents (see SN-5, L-14), Apps, Folders (the snap text) | views.txt `da9a0f3c…` |
| Folders | A typed home folder is refused with the true snap explanation (choose it in Folders). The portal chooser itself is **not applicable on the runner** (no xdg-desktop-portal session service, H-14): cited from arm64 (same code) | steps.txt |
| USB | **Not applicable on a runner** (no removable media): cited from arm64 | — |
| SN-1 on amd64 | Key file replaced: Start & open says "Saved keys cannot be read now: The keys saved in this app were locked with a different key than the one your desktop's keyring gave the app now… If the app's item in your keyring was replaced or removed, restore it…": the same words as on arm64 (run 1, with no saved key, showed the key-lost variant). Original key file put back: readable again | shots/sn1-started.txt `00d37311…` |
| Default `snap remove` | "railsapps removed (snap data snapshot saved)": snapshot set 1, 364 kB; `~/snap/railsapps` gone; 0 entries, 0 processes, 0 keyring items (SN-4) | uninstall-d.txt `dcaa114d…` |
| `snap remove --purge` (fresh install, one start) | No snapshot; `~/snap/railsapps` and `/var/snap/railsapps` gone; 0 entries, 0 processes, 0 keyring items; the other "named for the app" paths are the runner's own checkout and the downloaded package | purge.txt `11fb5908…` |

## Harness defects (not findings)

- H-1: the audit VM `isj-snap` kept a login keyring from 2026-12-23 with an unknown password, so the login collection stayed locked at session start. Handling: that keyring was moved aside to `~/sa-aside/keyrings-before-audit` (outside the evidence) and the session restarted; the collection was then unlocked as at login.
- H-2: `first.sh` pressed Start & open at the deb launcher's position (927,199, from `b801/lx.sh`). The snap launcher's buttons sit at y=221, so the first press hit empty space and nothing happened (shots/f1-L2-after-launcher.png). Handling: `press.sh` pressed once at 950,221 on the same launcher, which had never been pressed successfully; Firefox came up 4 s later (f1b-press.txt). The H-1 watch item result rests on that press.
- H-3: `pkill -f gnome-keyring-daemon` in the session restart matched the auditor's own `limactl shell` command and ended it (exit 255). Handling: `sa-vm/restart-session.sh` stops the session processes by exact name (`pkill -x`).
- H-4: typing a location into the portal chooser did not enable "Allow access". Handling: navigated Documents → "QA Notes" with the mouse, then Allow access (shots/g5–g7). Product behaviour (GTK portal dialog), not the app's.
- H-5: `browser.py` run without the session environment could not take the screen capture ("import: unable to open X server"). Page text and page screenshots were unaffected. Handling: the session.env is sourced before every browser step.
- H-6: in the upgrade pass, the first quiet-hours step used the 0.1.12 route (`#/settings/notifications`), which 0.1.11 does not have. Handling: set through 0.1.11's Settings › Notifications tab (`sa/quiet0111.py`, as the Linux audit's `u-state0111b.py`).
- H-7: the first try at the 0.1.11 agent's proposal named `/snap/railsapps/10/usr/bin/rails-mcp`, which 0.1.11 does not ship (its settings start a node bridge). Handling: `sa/bridge0111.sh` starts the server exactly as 0.1.11's settings say.
- H-8: 0.1.11's Start & open hands snap Firefox a `file://` page it cannot open (SNAP-B1 in 0.1.11). Handling: as in the Linux audit (its H-3), a copy of the launch page was opened in the same browser to sign in to 0.1.11, then deleted.
- H-9: `run_linux_lima.sh` (integrated journey) left `isj-snap` running at exit. The audit reused that VM, and it was stopped at the end.
- H-10 (amd64): installing `python3-selenium` waited about 15 minutes for the guest's unattended-upgrades to release the dpkg lock (as the Linux audit's amd64 H-3). The package's `chromium-driver` dependency made Ubuntu install the chromium snap (snap change 5) in the base VM `qa-linux-amd64`. The default browser stayed snap Firefox. Both packages are still installed in that base VM.
- H-11 (amd64): the base VM's login keyring started locked (old keyring, unknown password, as H-1). This does not matter for the strict snap, which never uses the keyring: 0 items with the app's attributes. It was left as found.
- H-12 (runner run 1): a privileged new-tab page in the runner's Firefox made browser.py's `live()` fail, so that run's web steps (the 0.1.11 state, sign-ins, approvals, folder) failed. Handling: run 2 adds a Firefox policy (no new-tab page) and `gh/tabs.py`, which closes tabs WebDriver cannot read.
- H-13 (runner run 1): `gh/ensure.py` opened a second tab that had not asked to be signed in (it shows the button "Ask the app window to sign this page in"), so no code was read. Handling: run 2 uses the app's own tab and `gh/devsign.sh` presses that button when shown.
- H-14 (runner): no xdg-desktop-portal session service on the runner, so the Folders chooser was not exercised there (cited from arm64).

## Evidence and scans

- Pass folders:
  - `vm-out/a-snap/`: clean install, 189 files.
  - `vm-out/u-snap/`: upgrade and purge, 217 files.
  - `vm-out/x-snap/`: amd64 reduced pass, 95 files.
  - `vm-out/g-snap-run1/`, `g-snap-run2/`, `g-snap-run3/`: the runner runs 53279401216, 53280847988, 53282871380 (119–277 files each; each SHA256SUMS checked after download).
- Each pass folder's `SHA256SUMS` was written inside the VM by ui_audit `common/evidence_index.py`, with the dummy key files as `--secret-file`. Result: no secret, no unredacted launch code.
- The agent token files were deleted by the uninstall/purge before the index ran, so they could not be passed as secret files. Instead the evidence was scanned for agent-token-shaped strings (`aga_` + 40 or more base64url characters), a pattern self-tested on a freshly generated token of the same format: 0 files, and 0 files containing `aga_` at all.
- On the controlling machine, a scan of this whole folder found:
  - 0 files with a stand-in-key-shaped string (`sk-standin-` + 20 or more characters);
  - 0 files with an agent-token-shaped string;
  - 0 files with an unredacted launch code.
  The looser `sk-standin-` match hits only the key generator line in `harness/ui_audit/common/standin_model.py` (identical to main) and the scan log itself. Results: `local/key-scan-host.txt`.
- Dummy-key fingerprints: arm64 `53c9bc180aa2`, amd64 `a89fd4a597e9`. Both keys were made inside their VMs, outside the evidence folders.
- `EVIDENCE-SHA256SUMS` in this folder lists every file here except itself and this report.
- `local/harness-sha256-at-start.txt` and `local/harness-sha256-at-end.txt` record the harness:
  - `harness/ui_audit` is identical to origin/main a911101d.
  - `harness/b801` and `harness/steps` are copies from the Linux audit.
  - `harness/sa` and `harness/sa-vm` were written during this audit.
- Local-only content, not for publication:
  - Full-screen screenshots show the guest account's display name in the XFCE panel.
  - Guest paths hold the guest home folder.
  - `u-snap/install-0111.txt` and `install-012-over-0111.txt` show the Store publisher's account name as snapd prints it.
  - `a-snap/shots/f1-page.txt` (and the page screenshots) show one device sign-in code. It was used once and is expired, and it is not a credential of lasting value.

## Rules kept

- VMs (one at a time):
  - snapsmoke (OS-store checks) ran first and was stopped.
  - isj-snap (journey and arm64 audit) was stopped after its stand-ins and Firefox were stopped by pid and the QAUSB loop image was unmounted.
  - qa-linux-amd64 (the amd64 reduced pass) ran after isj-snap was stopped. Its stand-ins and Firefox were stopped by pid or name, the two `/mnt` symlinks the auditor made were removed, and the VM was stopped.
  - GitHub-hosted runner: owner-authorized (coordinator message, 2027-01-02) scratch branch `scratch/snap-amd64-audit-29e29c73` with the workflow file only; three pushes, none printed a bypass; deleted remote and local afterwards.
  - The other agent's VM (isj-store-b9) and host processes were not touched.
- No real credential was used. The host Keychain, the installed macOS app, the owner's apps and private key files were not touched.
- No Store upload, release or login change (the runner installed the Store's public 0.1.11 locally only). No workflow dispatch, PR, merge or release action; the only push is the authorized scratch branch. No tracked file changed in the repository (scratch worktrees only).
