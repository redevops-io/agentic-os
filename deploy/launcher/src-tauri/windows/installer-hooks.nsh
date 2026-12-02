; NSIS installer hooks (bundle.windows.nsis.installerHooks in tauri.conf.json).
;
; Tauri's NSIS template writes the install location to  Software\<publisher>\<productName>  (the key's (default)
; value) and only removes it again when the "Delete app data" box is ticked. That is installation metadata, not user
; data: a real uninstall must not leave it behind. This hook removes it on every real uninstall.
;
; What it removes, and only this:
;   - the product key   Software\ReDevOps.io LLC\Agentic Apps R0-prime   (DeleteRegKey, not /ifempty: it is ours)
;   - the vendor key    Software\ReDevOps.io LLC                          (DeleteRegKey /ifempty: only when nothing else
;                                                                          lives under it, no subkey and no value)
; under SHCTX (the template's registry context: HKCU for the current-user install this product ships) and, for the
; "Installer Language" value the template always writes under HKCU, under HKCU too. No wildcard, no other key, no value,
; no folder: the app data folders are kept on purpose (docs/release/DATA_RETENTION.md).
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
; tests/test_nsis_uninstall_registry_hook.py, so a rename cannot silently leave the hook pointing at nothing.

!define R0P_VENDOR_KEY "Software\ReDevOps.io LLC"
!define R0P_PRODUCT_KEY "Software\ReDevOps.io LLC\Agentic Apps R0-prime"

!macro NSIS_HOOK_POSTUNINSTALL
  ${If} $UpdateMode <> 1
    DeleteRegKey SHCTX "${R0P_PRODUCT_KEY}"
    DeleteRegKey /ifempty SHCTX "${R0P_VENDOR_KEY}"
    DeleteRegKey HKCU "${R0P_PRODUCT_KEY}"
    DeleteRegKey /ifempty HKCU "${R0P_VENDOR_KEY}"
  ${EndIf}
!macroend
