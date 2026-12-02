"""Static guards for the NSIS uninstall hook that removes the product's own installation metadata.

Tauri's NSIS template writes the install path to `Software\\<publisher>\\<productName>` and only deletes it when the
"Delete app data" box is ticked, so an /S uninstall used to leave that key and the vendor key behind. The hook
(deploy/launcher/src-tauri/windows/installer-hooks.nsh, wired in by bundle.windows.nsis.installerHooks) removes them
on a real uninstall. These tests read the hook text and the config; the compiled behaviour is exercised on a hosted
Windows runner (see docs/release/DATA_RETENTION.md), not here.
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


def test_the_whole_body_is_conditional_on_not_update_mode():
    body = _macro_body()
    assert body[0] == "${If} $UpdateMode <> 1"
    assert body[-1] == "${EndIf}"
    inner = body[1:-1]
    assert inner, "the guarded block is empty"
    assert not any(ln.startswith(("${If}", "${Else", "${EndIf}")) for ln in inner), "no nested logic: one guard around the deletes"
    assert all(ln.startswith("DeleteRegKey ") for ln in inner)


def test_it_deletes_the_product_key_outright_and_the_vendor_key_only_when_empty():
    inner = _macro_body()[1:-1]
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


def test_nothing_is_deleted_by_wildcard_or_outside_the_two_keys():
    code = "\n".join(_code_lines())
    assert "*" not in code and "?" not in code
    assert code.count("DeleteRegKey") == 4
    for forbidden in ("DeleteRegValue", "RmDir", "Delete ", "RMDir", "/r ", "APPDATA", "LOCALAPPDATA", "BUNDLEID", "SHCTX\\", "EnumRegKey"):
        assert forbidden not in code, forbidden
    # the only registry roots named are SHCTX (the install's own hive) and HKCU
    assert set(re.findall(r"DeleteRegKey (?:/ifempty )?(\w+) ", code)) == {"SHCTX", "HKCU"}
    # the data folders stay: the hook names none of them (checked above); the retention doc's registry section says they are kept
    section = _retention_section()
    assert "the data folders in the table above" in section.split("- kept:", 1)[1]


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
    # the doc's data table names the folder the hook must not touch, and the section does not claim an HKLM install
    doc = (ROOT / "docs" / "release" / "DATA_RETENTION.md").read_text(encoding="utf-8")
    assert "%LOCALAPPDATA%\\io.redevops.agentic-apps\\" in doc.split("## What the Windows", 1)[0]
    assert "HKLM" not in section and "per-machine" not in section


def test_the_hook_comment_says_what_it_knows_about_upgrades_and_what_was_not_run():
    text = HOOK
    assert "does NOT run the old uninstaller" in text
    assert "have not been run on a machine" in text
    assert "would be deleted by" in text.replace("\n; ", " ")
