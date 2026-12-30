; NSIS installer hooks (bundle.windows.nsis.installerHooks in tauri.conf.json).
;
; Tauri's NSIS template writes the install location to  Software\<publisher>\<productName>  (the key's (default)
; value) and only removes it again when the "Delete app data" box is ticked. That is installation metadata, not user
; data: a real uninstall must not leave it behind. This hook removes it on every real uninstall.
;
; What it removes from the registry, and only this:
;   - the product key   Software\ReDevOps.io LLC\Agentic Apps R0-prime   (DeleteRegKey, not /ifempty: it is ours)
;   - the vendor key    Software\ReDevOps.io LLC                          (DeleteRegKey /ifempty: only when nothing else
;                                                                          lives under it, no subkey and no value)
; under SHCTX (the template's registry context: HKCU for the current-user install this product ships) and, for the
; "Installer Language" value the template always writes under HKCU, under HKCU too. No wildcard, no other key, no value.
; With the box unticked (the default, and always for /S and /P, which skip the page that has the box) no folder and no
; credential is touched: the app's data is kept on purpose (docs/release/DATA_RETENTION.md).
;
; "Delete the application data" ticked ($DeleteAppDataCheckboxState = 1, the template's own variable: tauri-bundler 2.9.4,
; the version tauri-cli 2.11.4 --locked builds with, sets it in un.ConfirmLeave from the box and nowhere else, so /S and /P
; leave it 0). The template then removes only $APPDATA\${BUNDLEID} and $LOCALAPPDATA\${BUNDLEID} (the launcher's
; io.redevops.agentic-apps.r0prime folders).
; The sidecar keeps its data under a different name, io.redevops.agentic-apps (APP_ID in agentic_os/desktop_sources.py and
; agentic_os/user_context/store.py, SIDECAR_APP_ID in src/credentials_key.rs), and the launcher keeps the master key of the
; encrypted credentials in Windows Credential Manager. This hook removes, and only this:
;   - the master key: the generic credential (CRED_TYPE_GENERIC = 1) whose target is
;     io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1 (credential_target(DEFAULT_SERVICE) in
;     src/credentials_key.rs, written there by CredWriteW), deleted by CredDeleteW with that exact target and type. No other
;     credential: CredDeleteW takes one exact name, no pattern. It acts on the signed-in user's credentials, which are the
;     ones the app wrote for a current-user install. Removed first, so the encrypted files are unreadable even if a file
;     below cannot be removed.
;   - the sidecar's four folders under %LOCALAPPDATA%\io.redevops.agentic-apps: audit (registration audit), authority
;     (authority, replay and capture databases, connected agents and their tokens, governed writes, dashboards), context
;     (user context, model egress and their audits) and credentials (the encrypted keys and key-check);
;   - %LOCALAPPDATA%\io.redevops.agentic-apps itself, only if it is then empty (RMDir without /r). It is not removed outright
;     because the frozen v0.3.2 line ("Agentic Apps", bundle identifier io.redevops.agentic-apps, whose Windows MSI was built
;     and signed) keeps its WebView2 data in the same folder (EBWebView): this product does not own the whole folder.
; Not touched: %APPDATA%\io.redevops.agentic-apps (this product writes nothing there; it is the frozen line's Tauri folder), and the
; ReDevOps folders shared with the command line and other editions (%LOCALAPPDATA%\ReDevOps, %APPDATA%\redevops,
; %USERPROFILE%\.agentic-os, %USERPROFILE%\.redevops). The folders are the default locations; a folder moved by an
; AGENTIC_OS_* override is not followed. Removing them with the app's sidecar or an agent still running has not been run on
; a machine.
;
; Everything under the product key goes with it: a future subkey or value for settings stored there would be deleted by
; this hook. Keep settings elsewhere (or change this hook) before adding any.
;
; It does nothing in update mode ($UpdateMode, the template's own flag, set from /UPDATE in un.onInit). In the Tauri
; template an upgrade does NOT run the old uninstaller: with $UpdateMode = 1 PageLeaveReinstall goes straight to
; reinst_done, and /S skips the page, so the new installer simply installs over the old one. The guard protects a manual
; "uninstall.exe /UPDATE". The one real path where an old uninstaller runs during an install is the "uninstall before
; installing" choice (interactive, or /P): it runs "uninstall.exe _?=<dir>" WITHOUT /UPDATE, so this hook removes the key;
; by reading the template, Section Install then writes the key again (WriteRegStr SHCTX "${MANUPRODUCTKEY}" "" $INSTDIR).
; That path, and a per-machine (HKLM) install, have not been run on a machine.
;
; The key names are literals, checked against tauri.conf.json (publisher, productName) by
; tests/test_nsis_uninstall_registry_hook.py, so a rename cannot silently leave the hook pointing at nothing. The data folder
; and credential names are literals too, checked by the same tests against the code that defines them (APP_ID, the
; sidecar's subfolder names, DEFAULT_SERVICE, ACCOUNT, credential_target).

!define R0P_VENDOR_KEY "Software\ReDevOps.io LLC"
!define R0P_PRODUCT_KEY "Software\ReDevOps.io LLC\Agentic Apps R0-prime"
!define R0P_SIDECAR_DATA "$LOCALAPPDATA\io.redevops.agentic-apps"
!define R0P_CREDENTIAL_TARGET "io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1"

!macro NSIS_HOOK_POSTUNINSTALL
  ${If} $UpdateMode <> 1
    DeleteRegKey SHCTX "${R0P_PRODUCT_KEY}"
    DeleteRegKey /ifempty SHCTX "${R0P_VENDOR_KEY}"
    DeleteRegKey HKCU "${R0P_PRODUCT_KEY}"
    DeleteRegKey /ifempty HKCU "${R0P_VENDOR_KEY}"
    ${If} $DeleteAppDataCheckboxState = 1
      SetShellVarContext current
      System::Call 'advapi32::CredDeleteW(w "${R0P_CREDENTIAL_TARGET}", i 1, i 0)'
      RMDir /r "${R0P_SIDECAR_DATA}\audit"
      RMDir /r "${R0P_SIDECAR_DATA}\authority"
      RMDir /r "${R0P_SIDECAR_DATA}\context"
      RMDir /r "${R0P_SIDECAR_DATA}\credentials"
      RMDir "${R0P_SIDECAR_DATA}"
    ${EndIf}
  ${EndIf}
!macroend
