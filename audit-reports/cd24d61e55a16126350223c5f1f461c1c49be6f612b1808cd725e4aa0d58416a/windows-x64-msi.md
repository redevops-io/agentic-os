# Real-build UI audit: Agentic Apps R0-prime_0.1.12_x64_en-US.msi (desktop 0.1.12, tag r0prime-v0.1.13, build 29e29c73)

- **Artifact:** `Agentic Apps R0-prime_0.1.12_x64_en-US.msi`, 342138880 bytes, sha256 `cd24d61e55a16126350223c5f1f461c1c49be6f612b1808cd725e4aa0d58416a`; signed by Windows signing run 53154790377 (Authenticode CN=ReDevOps.io LLC).
- **Source:** commit 29e29c73fc8e2941f107db9954f6d668b0a6640e, tree 2734f86c5b9d4daf16ef39cc7ccb3f0c0145c5b8.
- **Auditor:** independent agent (Claude). Hand-run harness: packaging/acceptance/ui_audit at main 8008dafa (tree b5de75a3, identical at 29e29c73).
- **Verdict: Blocker 0, Major 0.** Minor 12, Cosmetic 9: all known items, none new on the signed bytes.
- **Evidence:** the local audit folder indexed by EVIDENCE-SHA256SUMS sha256 `dd4795a65dca03a831ead6c830fef02ddc1908b39915ecceed571bf97bee4131`; each item below is cited by path and sha256 in the JSON record. Screenshots are not committed.

## Environment

- Proxmox VM, Windows 11 Pro 25H2 build 26200, AMD64, rolled back to a fixed snapshot before every phase; an admin user with UAC on, every step with the normal (Limited) token; installers in Downloads with Mark of the Web (ZoneId=3); Edge and WebView2 158/159; the real Windows Credential Manager.

## What was checked

| Check | Result |
|---|---|
| Authenticode | Installer and installed agentic-r0prime.exe, rails-mcp.exe, redevops-sidecar.exe (AMD64): `Valid`, CN=ReDevOps.io LLC, timestamped. Each equals the pre-sign payload plus the signature. UpgradeCode unchanged since 0.1.11; the ProductCode is new (the MSI is repacked around the signed payloads); upgrades leave one entry. |
| Mark of the Web | Double-click in Downloads, app running: no SmartScreen. |
| UAC | Install, upgrade and uninstall prompts: 'Verified publisher: ReDevOps.io LLC'. |
| Clean install (audit_session) | 19 of 19 steps ok, UAC approved by hand for install and uninstall. Per machine, one HKLM entry 0.1.12. UI text identical to the pre-sign pass apart from an MSI progress string and the ProductCode. |
| Upgrade from 0.1.11 GA with state, app running | Files in Use, 'unable to automatically close' (known WX-14), Finish; exit 0, one HKLM entry, data, agents and grants survive. |
| WX-1 | Nothing configured and keyed: the fixed wording; key read back after restart: true. |
| WX-2 | The direct-download Connect wording. |
| Authority both ways (grant made in 0.1.11) | Z1 held for Approve, 'Done and verified'; Z2 inside the grant: no redundant approval; Z5: no prompt; Z3 and Z4 outside the grant: refused. |
| B8-01 | S0, S2, FD-a, restore: truthful words; FD-a fdscan 0 ROW hits and 0 stand-in requests; after restoring only the Credential Manager item, 'its key is missing' and nothing sent. |
| WX-9 (MSI) | Uninstall with the app running (after the upgrade) and clean: everything kept, as documented; exit 0. |
| Routes, packaging | `/api/projects` 200, `/api/products*` 404; packaging matrix from the signed sidecar identical to the pre-sign matrix. |

## Findings

| ID | Severity | Finding |
|---|---|---|
| A-1 | minor | KNOWN (accepted), reused: the Ask Sidekick box shows no keyboard focus ring; shared UI bundle index-BFJulWVC.js / index-COFW0FN6.css, unchanged from the audited pre-sign bytes |
| L-16 | minor | KNOWN (owner ruling 2027-01-01): Activity can say 'Nothing has happened here yet. Missions, approvals and connected apps record what they do here.' after approvals or agent writes; seen on the clean install (where it is true), not re-checked after a write on Windows |
| MI-2 | minor | KNOWN (shared UI, recorded on the DMG), seen on Windows: a browser tab left open after the app quit and restarted shows both 'Nothing you saved is lost. This page keeps trying and refreshes by itself when the app answers again.' and '...this page cannot reconnect on its own.' |
| WX-12 | minor | KNOWN, reused from the pre-sign pass: with the NSIS per-user key present, the MSI Destination page defaults to the NSIS folder under AppData\Local |
| W-6 | minor | KNOWN, likely still present: after Authorize with a key in web Settings > Models, Edge shows its password-manager key icon in the address bar (the bubble was not captured) |
| WX-7 | minor | KNOWN, still present: the launcher Model view pre-ticks 'the words you type to Sidekick' and 'passages from documents you registered' |
| m-1 | minor | KNOWN, still present: after Save the line 'Saved http://127.0.0.1:18443 with its key. Test: The model answered.' is offscreen (y=-168) |
| WX-10 | minor | KNOWN, as documented (C13): default uninstalls keep the data and the credential-store key in Windows Credential Manager (MSI has no option) |
| MI-13 | minor | KNOWN (accepted), release note: Notifications set off in 0.1.11 are on again after the upgrade |
| WC-1 | minor | KNOWN (accepted), seen: the launcher home keeps the last 'Check this device' result after the model state changes |
| WC-2 | minor | KNOWN (accepted), seen: Sidekick says '... Test it there, then ask again.' in key-missing states |
| N-FD2 | minor | KNOWN (accepted), seen: the launcher hint 'Leave it empty to keep the key already saved for this address and model.' appears in FD and recovery states |
| WX-14 | cosmetic | KNOWN, still present: MSI upgrade and uninstall with the app running show 'Files in Use' / 'should be closed', then 'The setup was unable to automatically close all requested applications'; both exit 0 and leave no app process |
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
- R2k and FD-c on the MSI upgrade (run on the NSIS upgrade and both arm64 upgrades)
- WX-12 (MSI over an NSIS install): reused from the pre-sign pass
