# What the desktop app keeps, and what uninstalling leaves

Uninstalling the app removes the application. **It keeps your data**: captured notes, connected agents and their
authority records, approvals and their history, installed applications and their records, dashboard views and the replay
store. This is deliberate, so reinstalling or upgrading keeps your work. The install acceptance checks it after every
uninstall.

| System | Where the data is |
|---|---|
| Windows | `%LOCALAPPDATA%\io.redevops.agentic-apps\` |
| macOS | `~/Library/Application Support/io.redevops.agentic-apps/` (the launcher's cache: `~/Library/Caches/io.redevops.agentic-apps.r0prime/`) |
| Linux | `${XDG_STATE_HOME:-~/.local/state}/io.redevops.agentic-apps/` |

To remove everything, uninstall the app and then delete that folder. Before deleting it, revoke connected agents on the
app's Agents screen, or delete the folder while no agent is running: their token files are inside it. Export any
application you want to keep first (Applications, then Export).

## What the Windows (NSIS) uninstaller removes and keeps in the registry

The installer records where it installed the app under `HKCU\Software\ReDevOps.io LLC\Agentic Apps R0-prime`. That is installation metadata, not your data, so a real uninstall
removes it:

- removed: `Software\ReDevOps.io LLC\Agentic Apps R0-prime` (the product key, with its `(default)` install-path value);
- removed only if it is then empty (no subkeys, no values): `Software\ReDevOps.io LLC` (the vendor key). Another
  product's key under the vendor key is left alone, and so is the vendor key then;
- kept: all other registry keys and settings, and the data folders in the table above.

An upgrade is not an uninstall: the new installer installs over the old one without running the old uninstaller, so the
key is simply written again with the install folder. The uninstaller also leaves the key alone when it is run in its
update mode (`uninstall.exe /UPDATE`). The "uninstall before installing" choice of the setup runs the uninstaller without
that flag, so it removes the key and the setup writes it again afterwards. The MSI package removes its own registry
entries through Windows Installer's component handling and is not changed. The hook is
`deploy/launcher/src-tauri/windows/installer-hooks.nsh`.
