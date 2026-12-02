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
; under SHCTX (HKCU for the current-user install, HKLM for a per-machine one) and, for the "Installer Language" value
; the template always writes under HKCU, under HKCU too. No wildcard, no other key, no value, no folder: the app data
; folders are kept on purpose (docs/release/DATA_RETENTION.md).
;
; It does nothing in update mode: the template appends /UPDATE when an upgrade runs the old uninstaller, and the
; install directory is read back from this very key, so it must survive an upgrade. $UpdateMode is the template's own flag.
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
