"""The candidate acceptance run proves the installers' registry behaviour on the exact installers it is given: the install-location key must exist after an install
(so the later check cannot pass vacuously), name the install folder after an upgrade, and be gone after the uninstall; the vendor key must be gone unless it holds something
else. These tests read the workflow, the PowerShell script and the upgrade probe, so removing an assertion, or letting a key name drift from tauri.conf.json, is a visible change
of a test. The assertions themselves run only on the candidate's installers, on Windows runners (nothing here runs a Windows installer)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
WF = REPO / ".github" / "workflows" / "desktop-candidate-acceptance.yml"
PS1 = REPO / "packaging" / "acceptance" / "registry_metadata.ps1"
PROBE = REPO / "packaging" / "acceptance" / "upgrade_probe.py"
CONF = json.loads((REPO / "deploy" / "launcher" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
PUBLISHER, PRODUCT = CONF["bundle"]["publisher"], CONF["productName"]
sys.path.insert(0, str(REPO / "packaging" / "acceptance"))
import upgrade_probe as probe  # noqa: E402

SCRIPT = "./packaging/acceptance/registry_metadata.ps1"


def _steps(job: str) -> list:
    return yaml.safe_load(WF.read_text(encoding="utf-8"))["jobs"][job]["steps"]


def _by_id(job: str) -> dict:
    return {s["id"]: s for s in _steps(job) if "id" in s}


def _index(job: str, step_id: str) -> int:
    return [s.get("id") for s in _steps(job)].index(step_id)


# ------------------------------------------------------------------------------------------------ the candidate job (clean install, and install over the previous version)
def test_the_candidate_job_has_the_registry_assertions_in_order():
    ids = _by_id("candidate")
    for sid in ("registry-identity-windows", "registry-previous-windows", "registry-installed-windows", "registry-removed-windows"):
        assert sid in ids, sid
        assert "if" in ids[sid] and "runner.os == 'Windows'" in ids[sid]["if"]
        assert ids[sid].get("shell") == "pwsh"
        assert "continue-on-error" not in ids[sid]
    i = lambda x: _index("candidate", x)  # noqa: E731
    assert i("registry-identity-windows") < i("previous-install-windows") < i("registry-previous-windows") < i("install-windows") < i("registry-installed-windows")
    # after BOTH Windows uninstall steps, so it runs for the MSI and for the NSIS setup
    assert i("uninstall-msi") < i("registry-removed-windows") and i("uninstall-nsis") < i("registry-removed-windows")
    # the existing checks are still there
    for sid in ("previous-install-windows", "install-windows", "uninstall-msi", "uninstall-nsis", "retained"):
        assert sid in ids, sid


def test_each_step_calls_the_script_in_the_right_mode():
    ids = _by_id("candidate")
    run = lambda sid: ids[sid]["run"]  # noqa: E731
    assert f"{SCRIPT} -Mode Identity" in run("registry-identity-windows")
    for sid, label in (("registry-previous-windows", "previous install"), ("registry-installed-windows", "candidate install")):
        r = run(sid)
        assert f"{SCRIPT} -Mode Present" in r and "-InstallDir (Split-Path $env:SIDECAR)" in r and f"-Label '{label}'" in r
        assert "-CheckDefault" in r                                      # the NSIS setups: (default) must be the install folder
        assert "*.msi" in r                                              # ... and not the MSI, whose key holds InstallDir
    assert f"{SCRIPT} -Mode Removed -InstallDir (Split-Path $env:SIDECAR)" in run("registry-removed-windows")
    assert ids["registry-previous-windows"]["if"].endswith("env.OLD != ''")        # only when a previous version was installed


# ------------------------------------------------------------------------------------------------ the script
def _code(path: Path) -> str:
    return "\n".join(ln.split("#", 1)[0] for ln in path.read_text(encoding="utf-8").splitlines())


def test_the_script_reads_the_identity_from_tauri_conf_and_holds_no_copy_of_it():
    text = PS1.read_text(encoding="utf-8")
    assert "$c.bundle.publisher" in text and "$c.productName" in text
    assert "if (-not $publisher) { throw" in text and "if (-not $product) { throw" in text
    assert "Software\\$publisher\\$product" in text
    for copy in (PUBLISHER, PRODUCT):
        assert copy not in text, f"hand-typed copy of {copy!r}"
    # the default config path resolves to the real file
    m = re.search(r"\[string\]\$Conf = \(Join-Path \$PSScriptRoot '([^']+)'\)", text)
    assert m and (PS1.parent / m.group(1).replace("\\", "/")).resolve() == (REPO / "deploy/launcher/src-tauri/tauri.conf.json").resolve()


def test_the_script_checks_what_the_assertion_list_requires():
    t = PS1.read_text(encoding="utf-8")
    # (1) exists after install (not vacuous), default printed, absent after uninstall; ItemNotFound is the only "absent"
    assert "Test-Path -LiteralPath $Path" in t and "Get-Item -LiteralPath $Path -ErrorAction Stop" in t
    assert "catch [System.Management.Automation.ItemNotFoundException]" in t
    assert re.search(r"catch \{ throw \"cannot read \$\{Path\}", t)
    assert "does not exist after the $Label" in t and "(default) = '$default'" in t
    assert "$env:REG_PRODUCT_SEEN -ne '1'" in t and "vacuously" in t and "REG_PRODUCT_SEEN=1" in t
    assert "still exists after the uninstall" in t
    # (3) the (default) must equal the install folder when asked
    assert "if ($CheckDefault -and -not (Same-Dir $default $InstallDir)) { throw" in t
    # (2) the vendor key fails only when it exists AND is empty; otherwise what keeps it is printed
    assert "if ($sub.Count -eq 0 -and $val.Count -eq 0) { throw" in t and "is kept because it is not empty" in t
    # (4) what is left of the install folder is an INFO line in the job summary, never a failure
    assert "GITHUB_STEP_SUMMARY" in t and "INFO left under the install folder" in t
    left_block = t[t.index("INFO left under the install folder") - 400:t.index("INFO left under the install folder") + 200]
    assert "throw" not in left_block
    # it waits for the uninstaller's own copy in %TEMP% to finish before reading the keys
    assert "~nsu*" in t


# ------------------------------------------------------------------------------------------------ the upgrade job (upgrade_probe.py: previous -> candidate -> uninstall)
def test_the_upgrade_job_runs_the_probe_for_msi_and_nsis_and_the_probe_checks_the_registry():
    job = yaml.safe_load(WF.read_text(encoding="utf-8"))["jobs"]["upgrade"]
    kinds = {v["kind"] for v in job["strategy"]["matrix"]["variant"]}
    assert {"msi", "nsis"} <= kinds
    assert any("upgrade_probe.py" in s.get("run", "") for s in job["steps"])
    src = PROBE.read_text(encoding="utf-8")
    main = src[src.index("def main("):]
    assert main.count("reg.installed(") == 2                              # after the previous install and after the upgrade to the candidate
    assert main.index('reg.installed("previous install"') < main.index('reg.installed("after the upgrade to the candidate"') < main.index("inst.uninstall(a.candidate)") < main.index("reg.removed(folder)")
    assert "reg.leftovers(folder)" in main
    assert "registry: the product key was seen after an install" in src          # not vacuous
    assert "str(c.get(\"bundle\", {}).get(\"publisher\")" in src and "str(c.get(\"productName\")" in src
    for copy in (PUBLISHER, PRODUCT):
        assert copy not in src, f"hand-typed copy of {copy!r}"


def test_the_probe_reads_the_names_from_tauri_conf_and_applies_the_vendor_rule():
    assert probe.registry_identity() == (PUBLISHER, PRODUCT)
    assert probe.vendor_verdict(False, [], []) == (True, "gone")
    ok, detail = probe.vendor_verdict(True, [], [])
    assert not ok and "empty" in detail
    ok, detail = probe.vendor_verdict(True, ["Sibling"], [])
    assert ok and "Sibling" in detail
    ok, detail = probe.vendor_verdict(True, [], ["setting"])
    assert ok and "setting" in detail


def test_the_probe_registry_checks_are_a_no_op_off_windows():
    r = probe.Registry("nsis")
    assert r.on == (sys.platform == "win32")
    assert not probe.Registry("deb").on and not probe.Registry("dmg").on
