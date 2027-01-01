# Real-build UI audit: Agentic Apps R0-prime_0.1.12_x64-setup.exe (desktop 0.1.12, tag r0prime-v0.1.13, build 29e29c73)

- **Artifact:** `Agentic Apps R0-prime_0.1.12_x64-setup.exe`, 344507688 bytes, sha256 `62ee4d23748a46871ed6e60d9e3c849683470775825546d175d669193e90de09`; signed by Windows signing run 53154790377 (Authenticode CN=ReDevOps.io LLC).
- **Source:** commit 29e29c73fc8e2941f107db9954f6d668b0a6640e, tree 2734f86c5b9d4daf16ef39cc7ccb3f0c0145c5b8.
- **Auditor:** independent agent (Claude). Hand-run harness: packaging/acceptance/ui_audit at main 8008dafa (tree b5de75a3, identical at 29e29c73).
- **Verdict: Blocker 0, Major 0.** Minor 12, Cosmetic 8: all known items, none new on the signed bytes.
- **Evidence:** the local audit folder indexed by EVIDENCE-SHA256SUMS sha256 `dd4795a65dca03a831ead6c830fef02ddc1908b39915ecceed571bf97bee4131`; each item below is cited by path and sha256 in the JSON record. Screenshots are not committed.

## Environment

- Proxmox VM, Windows 11 Pro 25H2 build 26200, AMD64, rolled back to a fixed snapshot before every phase; an admin user with UAC on, every step with the normal (Limited) token; installers in Downloads with Mark of the Web (ZoneId=3); Edge and WebView2 158/159; the real Windows Credential Manager.

## What was checked

| Check | Result |
|---|---|
| Authenticode | Installer and installed agentic-r0prime.exe, rails-mcp.exe, redevops-sidecar.exe (AMD64) and uninstall.exe (I386): `Valid`, CN=ReDevOps.io LLC, timestamped; chain to Microsoft Identity Verification Root CA 2020. Each installed executable equals the pre-sign payload plus the signature (CheckSum, certificate entry, padding and table masked). |
| Mark of the Web | Double-click in Downloads (Explorer), app running: no SmartScreen, no Open File warning. Clean install through ShellExecute: the Welcome page first, no Open File warning. |
| Clean install (audit_session, wizard, app-data box cleared) | 19 of 19 steps ok. Per user, no UAC, one HKCU entry 0.1.12. UI text identical to the pre-sign pass apart from progress, hashes and signature fields. |
| Upgrade from 0.1.11 GA with state | Known WX-13 sequence; data, agents and grants survive; one entry 0.1.12; Finish has Run and Desktop shortcut on. |
| WX-1 | Nothing configured: 'No model is chosen yet…'. Keyed: names audit-standin-1 at 127.0.0.1:18443, 'it can be read now', key holder Windows Credential Manager. Key read back after restart: true. |
| WX-2 | Connect note: the settings 'hold no credential'; 7 read tools. |
| Authority both ways (grant made in 0.1.11) | Z1 install proposal held for Approve with truthful review, then 'Done and verified'; Z2 record write inside the grant: no redundant approval ('Nothing is waiting'); Z5 read inside the grant: no prompt; Z3 write and Z4 read outside the grant: refused ('not offered that capability'). |
| B8-01 | S2, S3a, R1, FD-b, R2, R2k, FD-a, FD-c, FDc-after: every surface as on the pre-sign bytes; fdscan 0 ROW hits in FD-b, FD-a, FD-c, FDc-after; 0 stand-in requests in S3a, FD-b, R2, FD-a, FD-c (FDc-after: 9 known 401s of a keyless row). |
| WX-9 | Box ticked after the upgrade, with foreign EBWebView content in the parent: Credential Manager item removed, only the foreign file left. Box cleared: everything kept (as documented). |
| Routes, packaging | `/api/projects` 200, `/api/products*` 404 (interactive views in the bytes, not mounted: known scope fact); packaging matrix from the signed sidecar identical to the pre-sign matrix. |

## Findings

| ID | Severity | Finding |
|---|---|---|
| A-1 | minor | KNOWN (accepted), reused: the Ask Sidekick box shows no keyboard focus ring; shared UI bundle index-BFJulWVC.js / index-COFW0FN6.css, unchanged from the audited pre-sign bytes |
| L-16 | minor | KNOWN (owner ruling 2027-01-01): Activity can say 'Nothing has happened here yet. Missions, approvals and connected apps record what they do here.' after approvals or agent writes; seen on the clean install (where it is true), not re-checked after a write on Windows |
| MI-2 | minor | KNOWN (shared UI, recorded on the DMG), seen on Windows: a browser tab left open after the app quit and restarted shows both 'Nothing you saved is lost. This page keeps trying and refreshes by itself when the app answers again.' and '...this page cannot reconnect on its own.' |
| WX-13 | minor | KNOWN, still present: the NSIS upgrade over 0.1.11 shows 'Already Installed', runs the full 0.1.11 uninstaller ('Delete the application data' unticked) and 'is running! Click OK to kill it'; the data survives |
| W-6 | minor | KNOWN, likely still present: after Authorize with a key in web Settings > Models, Edge shows its password-manager key icon in the address bar (the bubble was not captured) |
| WX-7 | minor | KNOWN, still present: the launcher Model view pre-ticks 'the words you type to Sidekick' and 'passages from documents you registered' |
| m-1 | minor | KNOWN, still present: after Save the line 'Saved http://127.0.0.1:18443 with its key. Test: The model answered.' is offscreen (y=-168) |
| WX-10 | minor | KNOWN, as documented (C13): default uninstalls keep the data and the credential-store key in Windows Credential Manager (the 'Delete the application data' box is cleared by default; ticked, it removes them: WX-9 fixed) |
| MI-13 | minor | KNOWN (accepted), release note: Notifications set off in 0.1.11 are on again after the upgrade |
| WC-1 | minor | KNOWN (accepted), seen: the launcher home keeps the last 'Check this device' result after the model state changes |
| WC-2 | minor | KNOWN (accepted), seen: Sidekick says '... Test it there, then ask again.' in key-missing states |
| N-FD2 | minor | KNOWN (accepted), seen: the launcher hint 'Leave it empty to keep the key already saved for this address and model.' appears in FD and recovery states |
| WX-3 | cosmetic | KNOWN, still present: '⌘K' in the Sidekick box |
| WX-4 | cosmetic | KNOWN, still present: Unix paths (~/.cursor/mcp.json, ~/.gemini/settings.json) in the Connect hints |
| CO-2 | cosmetic | KNOWN (WX-6), still present: About notices name 'the local macOS candidate (python-build-standalone CPython 3.12.10)' |
| CO-1 | cosmetic | KNOWN, still present: About shows '418 components listed' next to '423 of 423 entries' |
| CO-10 | cosmetic | KNOWN (accepted), still present: About lists 'Projects UI bundle (agentic_os/projects_ui) 0.8.8'; the UI pin 0.5.27+12d43f51 is only in about.json |
| CO-8 | cosmetic | KNOWN, still present: the launcher agent list says 'May read: projects.read, apps.use, apps.records.read, apps.records.write, apps.install' (writes listed under 'read') |
| C-BB1 | cosmetic | KNOWN (accepted, c-2), still present: Today shows '4 of 4 left' above five steps |
| WX-8 | cosmetic | KNOWN (CO-4), still present: a 127.0.0.1 model is labelled 'Inside your network' |

## Harness defects (not product findings)

- **H-1:** my scratch signatures step used Get-ChildItem -LiteralPath with -Include, which matched non-PE files; the PE machine read failed and the arm64 upgrade runs' signatures step failed (26/27). Handling: extension filter (scratch c7d92d2b); signatures taken again as scenario runs 53167654914 (MSI) and 53167666313 (NSIS) on the same bytes.
- **H-2:** the first 0.1.11 MSI install exited 1602: the UAC prompt (opened in the taskbar, not in front) was not answered in time. Handling: uacwait.sh (waits for consent.exe, screendumps) then Win+T, End, Enter, Alt+Y; reinstalled, exit 0.
- **H-3:** my CN phase setup omitted the Edge machine policy edge_cdp.ps1 needs; Edge opened no DevTools port and 4 of 19 audit_session steps failed (CN1). Handling: CN1 void except its install step; rolled back and rerun as CN2 on the same bytes with the policy set: 19/19.
- **H-4:** b801w_app 'up' failed (10061) in NU because Edge, opened by the app, had no DevTools port. Handling: closed the launcher, stopped the Edge the app had started, edge_cdp.ps1 -Mode on, then up.
- **H-5:** the release manifest on main (r0prime-v0.1.13.json) still names the d4588f2f bytes, so the arm64 workflow's sha check could not take the signed 29e29c73 containers. Handling: scratch manifest on the (deleted) scratch branch; this record is written with --source-commit and without --manifest.
- **H-6:** ua_web_authorize.py found no form on its first call (page not loaded). Handling: opened Settings > Models first and reran.

## Not covered

- reboot, a standard (non-admin) user, a second browser, offline start, an automated accessibility checker, a screen reader
- the W-6 bubble itself
- interactive views (not reachable on the desktop: known scope fact)
- L-16 after an approval or an agent write
- ticking the box on the old 0.1.11 uninstaller during the upgrade (the WX-13 path)
