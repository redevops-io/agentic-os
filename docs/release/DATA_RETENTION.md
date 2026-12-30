# What the desktop app keeps, and what uninstalling leaves

Uninstalling the app removes the application. **By default it keeps your data**: captured notes, connected agents and their
authority records, approvals and their history, installed applications and their records, dashboard views and the replay
store, your context, and the keys you gave the app (encrypted). This is deliberate, so reinstalling or upgrading keeps your
work. The install acceptance checks it after every uninstall. Only the Windows setup (NSIS) can also delete the data, when you
tick "Delete the application data" in its uninstaller.

The app keeps its data in two places on every system:

- **its folders** (below). The sidecar's folder is named `io.redevops.agentic-apps` and holds four folders: `audit` (the
  record of the folders you registered), `authority` (approval, permission, replay and capture databases, connected agents and
  their token files, governed writes, dashboards), `context` (what Sidekick knows about you, the model addresses you allowed and
  their audit files) and `credentials` (the keys you gave the app, encrypted, and a key check). The launcher's own folders are
  named `io.redevops.agentic-apps.r0prime` (window data, cache, the note of where the master key is);
- **one item in the operating system's credential store**: the master key that decrypts the files in `credentials`. It is
  never in the app's folders (except on Linux without a keyring, see below), so deleting the folders alone leaves the key, and
  deleting the key alone makes the saved keys unreadable.

| System | The sidecar's folder | The launcher's folders | The credential-store item |
|---|---|---|---|
| Windows | `%LOCALAPPDATA%\io.redevops.agentic-apps\` | `%APPDATA%\io.redevops.agentic-apps.r0prime\`, `%LOCALAPPDATA%\io.redevops.agentic-apps.r0prime\` | Windows Credential Manager, generic credential `io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1` |
| macOS | `~/Library/Application Support/io.redevops.agentic-apps/` | `~/Library/Application Support/io.redevops.agentic-apps.r0prime/`, `~/Library/Caches/io.redevops.agentic-apps.r0prime/`, and the WebKit, HTTPStorages, Saved Application State and Preferences entries named `io.redevops.agentic-apps.r0prime` in `~/Library` | Keychain generic password, service `io.redevops.agentic-apps.r0prime.credentials`, account `credential-store-master-key-v1` |
| Linux | `${XDG_STATE_HOME:-~/.local/state}/io.redevops.agentic-apps/` (`audit`, `authority`, `credentials`) and `${XDG_DATA_HOME:-~/.local/share}/io.redevops.agentic-apps/context/` | `~/.local/share/io.redevops.agentic-apps.r0prime/`, `~/.cache/io.redevops.agentic-apps.r0prime/`, `~/.config/io.redevops.agentic-apps.r0prime/` | Secret Service (GNOME Keyring, KWallet, KeePassXC) item `application=io.redevops.agentic-apps.r0prime`, `purpose=credential-store-master-key-v1`, label "rAIls Apps credential store key"; without a Secret Service, the file `~/.local/share/io.redevops.agentic-apps.r0prime/credentials-key` instead |

The Mac App Store build keeps everything in its App Sandbox container (`~/Library/Containers/io.redevops.agentic-apps.r0prime.mas/`)
and its key in the Keychain item with service `io.redevops.agentic-apps.credentials`, account `credential-store-master-key-v1`.

Folders shared with the `agentic-os` command line and other ReDevOps editions are not this app's alone, and no uninstaller
touches them: `%LOCALAPPDATA%\ReDevOps\`, `%APPDATA%\redevops\` (Windows), `~/.agentic-os/`, `~/.redevops/`,
`~/.config/redevops/` (on Windows `~` is `%USERPROFILE%`). They exist only if something that uses them was used; delete them yourself if nothing else of ours is
installed.

Before deleting the app's data by any route, revoke connected agents on the app's Agents screen, or do it while no agent is
running: their token files are in `authority`. Export any application you want to keep first (Applications, then Export).
Close the app first, so that no file is in use.

## What each uninstall leaves

### Windows, setup (NSIS), box unticked

The default, and always for a silent (`/S`) or passive (`/P`) uninstall, which do not show the page with the box. Removed: the
program, its shortcuts, its uninstall entry and the installation registry key (below). **Kept**: every folder in the Windows row
of the table and the Credential Manager item.

### Windows, setup (NSIS), "Delete the application data" ticked

Removed, in addition: the launcher's folders `%APPDATA%\io.redevops.agentic-apps.r0prime\` and
`%LOCALAPPDATA%\io.redevops.agentic-apps.r0prime\` (by Tauri's uninstaller); the Credential Manager item
`io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1` (only that one, by its exact name); the four
folders `audit`, `authority`, `context` and `credentials` in `%LOCALAPPDATA%\io.redevops.agentic-apps\`; and that folder itself
if nothing else is left in it. **Kept**: anything else in `%LOCALAPPDATA%\io.redevops.agentic-apps\` (the frozen "Agentic Apps"
0.1.0 line, which has the same name, keeps its window data there, in `EBWebView`), `%APPDATA%\io.redevops.agentic-apps\`
(only that line writes there), the shared ReDevOps folders above, and any folder you moved with an `AGENTIC_OS_*` setting. The
hook is `deploy/launcher/src-tauri/windows/installer-hooks.nsh`.

### Windows, MSI

The MSI has no option to delete data. Removed: the program, its shortcuts and its own registry entries. **Kept**: every folder in
the Windows row of the table and the Credential Manager item. To remove them, after uninstalling:

1. Delete `%LOCALAPPDATA%\io.redevops.agentic-apps\` (or only its `audit`, `authority`, `context` and `credentials` folders if
   the frozen "Agentic Apps" 0.1.0 line is also installed), `%APPDATA%\io.redevops.agentic-apps.r0prime\` and
   `%LOCALAPPDATA%\io.redevops.agentic-apps.r0prime\`.
2. Remove the master key: Control Panel, Credential Manager, Windows Credentials, Generic Credentials, the entry
   `io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1`, Remove. From a command prompt, `cmdkey /list`
   shows it as `LegacyGeneric:target=io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1`, and
   `cmdkey /delete:LegacyGeneric:target=io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1` removes it.

### macOS

Moving the app to the Trash removes only the app. **Kept**: every folder in the macOS row of the table and the Keychain item. To
remove them, delete the folders and the Keychain item: in Keychain Access, the item `io.redevops.agentic-apps.r0prime.credentials`
(Delete), or `security delete-generic-password -s io.redevops.agentic-apps.r0prime.credentials -a credential-store-master-key-v1`.
For the Mac App Store build, the container named above and the item `io.redevops.agentic-apps.credentials` (same account).

### Linux (deb, AppImage)

Removing the deb package (`apt remove` or `apt purge`) or deleting the AppImage removes only the program; neither touches your
home folder. **Kept**: every folder in the Linux row of the table and the keyring item (or the key file). To remove them, delete
the folders and the keyring item (attributes `application=io.redevops.agentic-apps.r0prime`,
`purpose=credential-store-master-key-v1`), for example with your keyring's app (the item labelled "rAIls Apps credential store
key") or `secret-tool clear application io.redevops.agentic-apps.r0prime purpose credential-store-master-key-v1`. Without a
keyring the key is the file `credentials-key` in `~/.local/share/io.redevops.agentic-apps.r0prime/`, which goes with that folder.

## What the Windows (NSIS) uninstaller removes and keeps in the registry

The installer records where it installed the app under `HKCU\Software\ReDevOps.io LLC\Agentic Apps R0-prime`. That is installation metadata, not your data, so a real uninstall
removes it:

- removed: `Software\ReDevOps.io LLC\Agentic Apps R0-prime` (the product key, with its `(default)` install-path value);
- removed only if it is then empty (no subkeys, no values): `Software\ReDevOps.io LLC` (the vendor key). Another
  product's key under the vendor key is left alone, and so is the vendor key then;
- kept: all other registry keys and settings. The data folders and the credential item are removed only as described
  above.

An upgrade over an installed version runs the old version's uninstaller first. On its default path the setup reports
that the app is already installed and takes its "uninstall before installing" choice, which runs the old uninstaller
without the update flag. That uninstaller shows its own "Delete the application data" box: leave it clear to keep your
data, keys and agents across the upgrade. Ticking it there removes them exactly as an uninstall would, by the rules of
the version being removed. It also removes the key, and the new setup writes the key again afterwards. Run in its update
mode (`uninstall.exe /UPDATE`), the uninstaller leaves the key alone. The MSI package removes its own registry
entries through Windows Installer's component handling and is not changed. The hook is
`deploy/launcher/src-tauri/windows/installer-hooks.nsh`.
