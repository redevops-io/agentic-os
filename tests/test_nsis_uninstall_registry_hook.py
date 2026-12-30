"""Static guards for the NSIS uninstall hook that removes the product's own installation metadata, and its own data when asked.

Tauri's NSIS template writes the install path to `Software\\<publisher>\\<productName>` and only deletes it when the
"Delete app data" box is ticked, so an /S uninstall used to leave that key and the vendor key behind. The hook
(deploy/launcher/src-tauri/windows/installer-hooks.nsh, wired in by bundle.windows.nsis.installerHooks) removes them
on a real uninstall. With the box ticked the template removes only the launcher's identifier folders, so the hook also
removes the sidecar's data folders (io.redevops.agentic-apps) and the Credential Manager item that holds their master key
(real-build audit of the signed 0.1.12 NSIS setup, WX-9). These tests read the hook text, the config and the code that
names those folders and that item; the compiled behaviour is exercised on a Windows machine, not here.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_TAURI = ROOT / "deploy" / "launcher" / "src-tauri"
CONF = json.loads((SRC_TAURI / "tauri.conf.json").read_text(encoding="utf-8"))
HOOK_REL = "windows/installer-hooks.nsh"
HOOK = (SRC_TAURI / HOOK_REL).read_text(encoding="utf-8")

VENDOR = "Software\\ReDevOps.io LLC"
PRODUCT = "Software\\ReDevOps.io LLC\\Agentic Apps R0-prime"
SIDECAR_DATA = "$LOCALAPPDATA\\io.redevops.agentic-apps"
SIDECAR_FOLDERS = ("audit", "authority", "context", "credentials")
CREDENTIAL_TARGET = "io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1"
#: tauri-bundler 2.9.4 (the one tauri-cli 2.11.4 --locked builds with): its installer.nsi declares this variable, sets it in
#: un.ConfirmLeave from the "Delete the application data" box and nowhere else (so /S and /P leave it unset), and inserts
#: NSIS_HOOK_POSTUNINSTALL after its own "delete app data" block in Section Uninstall.
TAURI_CLI = "2.11.4"
CHECKBOX_VAR = "$DeleteAppDataCheckboxState"


def _code_lines() -> list[str]:
    """The hook without comments and blank lines."""
    out = []
    for raw in HOOK.splitlines():
        line = raw.split(";", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _macro_body() -> list[str]:
    lines = _code_lines()
    start = lines.index("!macro NSIS_HOOK_POSTUNINSTALL")
    end = lines.index("!macroend")
    return lines[start + 1:end]


def test_the_config_wires_the_hook_in_and_the_file_exists():
    assert CONF["bundle"]["windows"]["nsis"]["installerHooks"] == HOOK_REL
    assert (SRC_TAURI / HOOK_REL).is_file()
    # the MSI configuration is left as it was
    assert CONF["bundle"]["windows"]["wix"] == {"upgradeCode": "f13fc625-f77d-5c30-b308-a3c3ec1045fc"}


def test_the_key_literals_are_the_ones_the_installer_writes_from_the_config():
    # the template writes Software\${MANUFACTURER}\${PRODUCTNAME}: publisher and productName from tauri.conf.json
    assert CONF["bundle"]["publisher"] == "ReDevOps.io LLC"
    assert CONF["productName"] == "Agentic Apps R0-prime"
    assert VENDOR == f"Software\\{CONF['bundle']['publisher']}"
    assert PRODUCT == f"{VENDOR}\\{CONF['productName']}"
    defs = dict(re.findall(r'^!define (R0P_\w+) "([^"]*)"$', "\n".join(_code_lines()), re.M))
    assert defs["R0P_VENDOR_KEY"] == VENDOR
    assert defs["R0P_PRODUCT_KEY"] == PRODUCT


def test_only_the_post_uninstall_macro_is_defined():
    macros = [ln for ln in _code_lines() if ln.startswith("!macro ")]
    assert macros == ["!macro NSIS_HOOK_POSTUNINSTALL"]
    assert _code_lines().count("!macroend") == 1


def _registry_lines() -> list[str]:
    inner = _macro_body()[1:-1]
    return inner[:inner.index(f"${{If}} {CHECKBOX_VAR} = 1")]


def _data_block() -> list[str]:
    """The lines run only when the box was ticked (inside the update-mode guard)."""
    inner = _macro_body()[1:-1]
    start = inner.index(f"${{If}} {CHECKBOX_VAR} = 1")
    assert inner[-1] == "${EndIf}"
    return inner[start + 1:-1]


def test_the_whole_body_is_conditional_on_not_update_mode():
    body = _macro_body()
    assert body[0] == "${If} $UpdateMode <> 1"
    assert body[-1] == "${EndIf}"
    inner = body[1:-1]
    assert inner, "the guarded block is empty"
    # one nested guard only: the ticked box, around the data deletes; the registry deletes come first and are unconditional
    guards = [ln for ln in inner if ln.startswith(("${If}", "${Else", "${EndIf}", "${AndIf}", "${OrIf}", "${Unless}"))]
    assert guards == [f"${{If}} {CHECKBOX_VAR} = 1", "${EndIf}"]
    assert all(ln.startswith("DeleteRegKey ") for ln in _registry_lines())


def test_it_deletes_the_product_key_outright_and_the_vendor_key_only_when_empty():
    inner = _registry_lines()
    assert inner == [
        'DeleteRegKey SHCTX "${R0P_PRODUCT_KEY}"',
        'DeleteRegKey /ifempty SHCTX "${R0P_VENDOR_KEY}"',
        'DeleteRegKey HKCU "${R0P_PRODUCT_KEY}"',
        'DeleteRegKey /ifempty HKCU "${R0P_VENDOR_KEY}"',
    ]
    for ln in inner:
        if "R0P_PRODUCT_KEY" in ln:
            assert "/ifempty" not in ln
        else:
            assert "/ifempty" in ln


def test_nothing_is_deleted_by_wildcard_or_outside_the_named_keys_folders_and_credential():
    code = "\n".join(_code_lines())
    assert "*" not in code and "?" not in code
    assert code.count("DeleteRegKey") == 4
    for forbidden in ("DeleteRegValue", "Delete ", "RmDir", "$APPDATA", "$PROFILE", "BUNDLEID", "SHCTX\\", "EnumRegKey", "FindFirst", "cmdkey",
                      "CredEnumerate", "ExecWait", "nsExec", "Exec "):
        assert forbidden not in code, forbidden
    # the only registry roots named are SHCTX (the install's own hive) and HKCU
    assert set(re.findall(r"DeleteRegKey (?:/ifempty )?(\w+) ", code)) == {"SHCTX", "HKCU"}
    # the only folder root named is the user's %LOCALAPPDATA%, once (the sidecar's folder)
    assert code.count("$LOCALAPPDATA") == 1 and set(re.findall(r"\$[A-Z]+\b", code)) == {"$LOCALAPPDATA"}
    # folders and the credential are touched only in the ticked-box block, and only these
    outside = [ln for ln in _code_lines() if ln not in _data_block()]
    assert not any(("RMDir" in ln or "System::" in ln or "SetShellVarContext" in ln) for ln in outside)
    assert code.count("RMDir") == len(SIDECAR_FOLDERS) + 1 and code.count("System::Call") == 1


def test_with_the_box_ticked_it_removes_the_credential_first_then_the_sidecar_folders_and_the_parent_only_if_empty():
    assert _data_block() == [
        "SetShellVarContext current",
        """System::Call 'advapi32::CredDeleteW(w "${R0P_CREDENTIAL_TARGET}", i 1, i 0)'""",
        'RMDir /r "${R0P_SIDECAR_DATA}\\audit"',
        'RMDir /r "${R0P_SIDECAR_DATA}\\authority"',
        'RMDir /r "${R0P_SIDECAR_DATA}\\context"',
        'RMDir /r "${R0P_SIDECAR_DATA}\\credentials"',
        'RMDir "${R0P_SIDECAR_DATA}"',
    ]
    defs = dict(re.findall(r'^!define (R0P_\w+) "([^"]*)"$', "\n".join(_code_lines()), re.M))
    assert defs["R0P_SIDECAR_DATA"] == SIDECAR_DATA
    assert defs["R0P_CREDENTIAL_TARGET"] == CREDENTIAL_TARGET
    assert set(defs) == {"R0P_VENDOR_KEY", "R0P_PRODUCT_KEY", "R0P_SIDECAR_DATA", "R0P_CREDENTIAL_TARGET"}
    # the parent folder is removed only when empty (no /r): the frozen line's WebView2 data may share it
    assert 'RMDir /r "${R0P_SIDECAR_DATA}"' not in "\n".join(_code_lines())


def test_the_sidecar_folders_are_the_ones_the_sidecar_writes_on_windows():
    """Every per-user folder the packaged sidecar writes on Windows, computed by the code that decides it, is one the hook removes."""
    import ntpath

    from agentic_os import desktop_credentials, desktop_profile, desktop_sources
    from agentic_os.user_context import store as ucs

    env, home = {"LOCALAPPDATA": "C:\\L"}, "C:\\H"
    base = SIDECAR_DATA.replace("$LOCALAPPDATA", "C:\\L")
    assert desktop_sources.APP_ID == ucs.APP_ID == ntpath.basename(base) == "io.redevops.agentic-apps"
    found = {
        ntpath.dirname(desktop_sources.default_audit_path(env, home, "win32")),
        desktop_profile.state_dir(env, home, "win32"),
        ucs.default_dir(env, home, "win32"),
        desktop_credentials.default_root(env, home, "win32"),
    }
    assert found == {ntpath.join(base, f) for f in SIDECAR_FOLDERS}
    assert desktop_credentials.SUBDIR == "credentials" and desktop_profile.STATE_SUBDIR == "authority"
    # the launcher computes the same credentials folder (it reads it to decide whether a new key may be made)
    rs = (SRC_TAURI / "src" / "credentials_key.rs").read_text(encoding="utf-8")
    assert 'pub const SIDECAR_APP_ID: &str = "io.redevops.agentic-apps";' in rs
    assert 'pub const RECORDS_SUBDIR: &str = "credentials";' in rs


def test_the_credential_target_is_the_one_the_launcher_writes_on_windows():
    rs = (SRC_TAURI / "src" / "credentials_key.rs").read_text(encoding="utf-8")
    service = re.search(r'^pub const DEFAULT_SERVICE: &str = "([^"]+)";$', rs, re.M).group(1)
    account = re.search(r'^pub const ACCOUNT: &str = "([^"]+)";$', rs, re.M).group(1)
    assert 'format!("{service}/{ACCOUNT}")' in rs                         # credential_target
    assert CREDENTIAL_TARGET == f"{service}/{account}"
    # a generic credential (CRED_TYPE_GENERIC = 1, the hook's second argument) named by that target, written by CredWriteW
    credman = rs[rs.index("mod credman {"):]
    assert "Type: CRED_TYPE_GENERIC," in credman and "TargetName: target.as_mut_ptr()," in credman
    assert "wide(&super::credential_target(service))" in credman
    # the Windows build uses the default flavour's item (the mas flavour is macOS only)
    assert "fn default_service(mas: bool)" in rs and "MAS_SERVICE" not in CREDENTIAL_TARGET


def test_the_template_the_hook_relies_on_is_the_one_the_builds_use():
    """The checkbox variable and the hook's place were read from tauri-bundler 2.9.4, which tauri-cli 2.11.4 (--locked) builds with.
    A different tauri-cli must make somebody read the template again."""
    pins = set()
    for wf in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        pins |= set(re.findall(r"cargo install tauri-cli --version (\S+)", wf.read_text(encoding="utf-8")))
    assert pins == {TAURI_CLI}, pins
    assert f"TAURI_CLI_VERSION={TAURI_CLI}" in (ROOT / "packaging" / "toolchain.env").read_text(encoding="utf-8").splitlines()
    assert "tauri-bundler 2.9.4" in HOOK and "tauri-cli 2.11.4" in HOOK


def test_the_hook_is_a_recorded_build_input():
    src = (ROOT / "packaging" / "tools" / "build_manifest.py").read_text(encoding="utf-8")
    assert '"deploy/launcher/src-tauri/windows/*.nsh"' in src


def _retention_section() -> str:
    doc = (ROOT / "docs" / "release" / "DATA_RETENTION.md").read_text(encoding="utf-8")
    heading = "## What the Windows (NSIS) uninstaller removes and keeps in the registry"
    assert heading in doc
    return doc.split(heading, 1)[1]


def test_the_retention_doc_says_what_the_uninstaller_removes_and_keeps():
    section = _retention_section()
    assert f"- removed: `{PRODUCT}`" in section
    assert f"- removed only if it is then empty (no subkeys, no values): `{VENDOR}`" in section
    assert "- kept:" in section
    # the doc's data table names the sidecar's folder, and the section does not claim an HKLM install
    doc = (ROOT / "docs" / "release" / "DATA_RETENTION.md").read_text(encoding="utf-8")
    assert "%LOCALAPPDATA%\\io.redevops.agentic-apps\\" in doc.split("## What the Windows", 1)[0]
    assert "HKLM" not in section and "per-machine" not in section


def test_the_retention_doc_says_what_each_uninstall_path_leaves_and_names_the_credential_item():
    doc = (ROOT / "docs" / "release" / "DATA_RETENTION.md").read_text(encoding="utf-8")
    for path in ("### Windows, setup (NSIS), box unticked", "### Windows, setup (NSIS), \"Delete the application data\" ticked",
                 "### Windows, MSI", "### macOS", "### Linux (deb, AppImage)"):
        assert path in doc, path
    assert CREDENTIAL_TARGET in doc and "cmdkey" in doc
    for f in SIDECAR_FOLDERS:
        assert f"`{f}`" in doc, f
    # every platform names its OS credential-store item
    assert "io.redevops.agentic-apps.r0prime.credentials" in doc.split("### macOS", 1)[1].split("### Linux", 1)[0]
    assert "purpose=credential-store-master-key-v1" in doc.split("### Linux (deb, AppImage)", 1)[1]


def test_the_hook_comment_says_what_it_knows_about_upgrades_and_what_was_not_run():
    text = HOOK
    assert "does NOT run the old uninstaller" in text
    assert "have not been run on a machine" in text
    assert "would be deleted by" in text.replace("\n; ", " ")
