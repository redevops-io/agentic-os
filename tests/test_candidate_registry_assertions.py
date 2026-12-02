"""The candidate acceptance run proves the installers' registry behaviour on the exact installers it is given: the install-location key must exist after an install
(so the later check cannot pass vacuously), name the install folder after an upgrade, and be gone after the uninstall; the vendor key must be gone unless it holds something
else. These tests read the workflow, the PowerShell script and the upgrade probe, so removing an assertion, weakening one (an always-false `if:`, an inverted throw, a zero
wait), or letting a key name drift from tauri.conf.json is a visible change of a test. PowerShell is not available here: the exact condition strings are asserted. The
assertions themselves run only on the candidate's installers, on Windows runners (nothing here runs a Windows installer)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WF = REPO / ".github" / "workflows" / "desktop-candidate-acceptance.yml"
HARNESS = REPO / ".github" / "workflows" / "acceptance-harness.yml"
PS1 = REPO / "packaging" / "acceptance" / "registry_metadata.ps1"
PROBE = REPO / "packaging" / "acceptance" / "upgrade_probe.py"
CONF = json.loads((REPO / "deploy" / "launcher" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
PUBLISHER, PRODUCT = CONF["bundle"]["publisher"], CONF["productName"]
sys.path.insert(0, str(REPO / "packaging" / "acceptance"))
import upgrade_probe as probe  # noqa: E402

SCRIPT = "./packaging/acceptance/registry_metadata.ps1"
IN_DIR = "-InstallDir (Split-Path $env:SIDECAR)"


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
        assert ids[sid].get("shell") == "pwsh"
        assert "continue-on-error" not in ids[sid]
    i = lambda x: _index("candidate", x)  # noqa: E731
    assert i("registry-identity-windows") < i("previous-install-windows") < i("registry-previous-windows") < i("install-windows") < i("registry-installed-windows")
    # after BOTH Windows uninstall steps, so it runs for the MSI and for the NSIS setup
    assert i("uninstall-msi") < i("registry-removed-windows") and i("uninstall-nsis") < i("registry-removed-windows")
    # the existing checks are still there
    for sid in ("previous-install-windows", "install-windows", "uninstall-msi", "uninstall-nsis", "retained"):
        assert sid in ids, sid


def test_the_step_conditions_are_exactly_these_not_weakened():
    ids = _by_id("candidate")
    assert ids["registry-identity-windows"]["if"] == "runner.os == 'Windows'"
    assert ids["registry-installed-windows"]["if"] == "runner.os == 'Windows'"
    assert ids["registry-removed-windows"]["if"] == "runner.os == 'Windows'"
    assert ids["registry-previous-windows"]["if"] == "runner.os == 'Windows' && env.OLD != ''"      # only when a previous version was installed
    for sid in ("registry-identity-windows", "registry-previous-windows", "registry-installed-windows", "registry-removed-windows"):
        assert "always()" not in ids[sid]["if"] and "false" not in ids[sid]["if"]


def test_each_step_calls_the_script_in_exactly_this_form_without_array_splatting():
    ids = _by_id("candidate")
    run = lambda sid: ids[sid]["run"].strip()  # noqa: E731
    assert run("registry-identity-windows") == f"{SCRIPT} -Mode Identity"
    assert run("registry-previous-windows") == (f"{SCRIPT} -Mode Present {IN_DIR} -Label 'previous install' -IdentityFrom Installed "
                                                "-CheckDefault:($env:OLD -notlike '*.msi')")
    assert run("registry-installed-windows") == f"{SCRIPT} -Mode Present {IN_DIR} -Label 'candidate install' -CheckDefault:($env:NEW -notlike '*.msi')"
    assert run("registry-removed-windows") == f"{SCRIPT} -Mode Removed {IN_DIR}"
    # an array of strings that start with a dash is bound BY POSITION in PowerShell: never splat one into this script
    for sid in ("registry-identity-windows", "registry-previous-windows", "registry-installed-windows", "registry-removed-windows"):
        r = run(sid)
        assert "@cd" not in r and not re.search(r"@\(\s*['\"]-", r) and not re.search(r"\s@\w+", r), sid


# ------------------------------------------------------------------------------------------------ the script
def test_the_script_reads_the_identity_from_tauri_conf_and_holds_no_copy_of_it():
    text = PS1.read_text(encoding="utf-8")
    assert "$c.bundle.publisher" in text and "$c.productName" in text
    assert "if (-not $publisher) { throw" in text and "if (-not $product) { throw" in text
    assert 'Vendor = "HKCU:\\Software\\$Publisher"; ProductKey = "HKCU:\\Software\\$Publisher\\$Product"' in text
    for copy in (PUBLISHER, PRODUCT):
        assert copy not in text, f"hand-typed copy of {copy!r}"
    m = re.search(r"\[string\]\$Conf = \(Join-Path \$PSScriptRoot '([^']+)'\)", text)
    assert m and (PS1.parent / m.group(1).replace("\\", "/")).resolve() == (REPO / "deploy/launcher/src-tauri/tauri.conf.json").resolve()
    # PowerShell variable names are case-insensitive: the parameter $Conf must not be shadowed by a variable of another case
    assert not re.search(r"^\$conf\s*=", text, re.M | re.I)


def test_the_script_identity_comes_from_the_installed_product_and_a_mismatch_fails_loudly():
    t = PS1.read_text(encoding="utf-8")
    assert "$Publisher" in t and "DisplayName" in t and "Uninstall" in t
    assert "[ValidateSet('InstalledAndConf', 'Installed')][string]$IdentityFrom = 'InstalledAndConf'" in t
    assert "if ($inst.Publisher -cne $confId.Publisher -or $inst.Product -cne $confId.Product) {" in t
    assert "identity mismatch:" in t and "$($confId.Source)" in t and "$($inst.Source)" in t          # both values and where each came from
    assert "at commit $commit" in t                                                                   # the checkout's commit is printed
    assert "if ($ids.Count -ne 1) { throw" in t                                                      # exactly one installed product entry
    # the previous version keeps its own (possibly older) identity and never writes the candidate's
    assert t.count('"REG_PRODUCT_SEEN=1"') == 1 and "if ($IdentityFrom -eq 'InstalledAndConf') {\n      \"REG_PRODUCT_SEEN=1\"" in t


def test_the_script_checks_what_the_assertion_list_requires_with_the_exact_conditions():
    t = PS1.read_text(encoding="utf-8")
    # (1) exists after install (not vacuous), default printed, absent after uninstall; ItemNotFound is the only "absent"; transient read errors are retried
    assert "$exists = Test-Path -LiteralPath $Path" in t and "Get-Item -LiteralPath $Path -ErrorAction Stop" in t
    assert "catch [System.Management.Automation.ItemNotFoundException] { $item = $null }" in t
    assert "if ($try -lt 5) { Start-Sleep -Milliseconds 300; continue }" in t and "if ($try -ge 5) { throw \"Test-Path ($exists) and Get-Item disagree" in t
    assert "if (-not $k) { throw \"$($id.ProductKey) does not exist after the $Label" in t
    assert "(default) = '$default'" in t
    assert "if ($env:REG_PRODUCT_SEEN -ne '1' -or -not $env:REG_PUBLISHER -or -not $env:REG_PRODUCT) { throw" in t and "vacuously" in t
    # the product key must be GONE: a throw when it is still there (not inverted), after the wait
    assert re.search(r"\n    \$k = Get-RegKey \$id\.ProductKey\n    if \(\$k\) \{ throw \"\$\(\$id\.ProductKey\) still exists after the uninstall", t)
    assert "if (-not $k) { throw \"$($id.ProductKey) still exists" not in t
    # the wait is a parameter, 120 s by default, and the loop really uses it
    assert "[int]$WaitSeconds = 120" in t and "$end = (Get-Date).AddSeconds($WaitSeconds)" in t and "} while ((Get-Date) -lt $end)" in t
    # (3) the (default) must equal the install folder when asked
    assert "if ($CheckDefault -and -not (Same-Dir $default $InstallDir)) { throw" in t
    # (2) the vendor key fails only when it exists AND is empty; otherwise what keeps it is printed
    assert "if ($sub.Count -eq 0 -and $val.Count -eq 0) { throw" in t and "is kept because it is not empty" in t
    assert "$v = Get-RegKey $id.Vendor\n    if (-not $v) {" in t
    # (4) what is left of the install folder is an INFO line in the job summary, never a failure
    assert "GITHUB_STEP_SUMMARY" in t and "INFO left under the install folder" in t
    tail = t[t.index("# INFO only"):]
    assert "throw" not in tail
    # the uninstaller's own copy: the process path and the process name are matched, not %TEMP% (its 8.3 form differs)
    assert "$_.Path -like '*\\~nsu*'" in t and "$_.ProcessName -like 'Un_*'" in t and "$env:TEMP" not in t


def test_the_harness_workflow_parses_the_script_with_the_powershell_parser_on_windows():
    wf = yaml.safe_load(HARNESS.read_text(encoding="utf-8"))
    steps = wf["jobs"]["harness"]["steps"]
    s = [x for x in steps if "registry_metadata.ps1" in x.get("run", "")]
    assert len(s) == 1 and s[0]["if"] == "runner.os == 'Windows'" and s[0]["shell"] == "pwsh"
    assert "[System.Management.Automation.Language.Parser]::ParseFile(" in s[0]["run"] and "throw" in s[0]["run"]
    assert "windows-2022" in wf["jobs"]["harness"]["strategy"]["matrix"]["os"]


# ------------------------------------------------------------------------------------------------ the upgrade job (upgrade_probe.py: previous -> candidate -> uninstall)
def test_the_upgrade_job_runs_the_probe_for_msi_and_nsis_and_the_probe_checks_the_registry():
    job = yaml.safe_load(WF.read_text(encoding="utf-8"))["jobs"]["upgrade"]
    kinds = {v["kind"] for v in job["strategy"]["matrix"]["variant"]}
    assert {"msi", "nsis"} <= kinds
    assert any("upgrade_probe.py" in s.get("run", "") for s in job["steps"])
    src = PROBE.read_text(encoding="utf-8")
    main = src[src.index("def main("):]
    assert main.count("reg.installed(") == 2
    assert main.index('reg.installed("previous install"') < main.index('reg.installed("after the upgrade to the candidate"') < main.index("inst.uninstall(a.candidate)") < main.index("reg.removed(folder)")
    assert 'reg.installed("previous install", os.path.dirname(inst.side), previous=True)' in main
    assert "reg.leftovers(folder)" in main
    # a failure in the registry checks is recorded and the check of the person's stores after it still runs
    assert main.index("reg.removed(folder)") < main.index('check("registry: the checks after the uninstall ran"') < main.index("uninstall: the person's approval and application stores are still there")
    assert "registry: the product key was seen after an install" in src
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


# ------------------------------------------------------------------------------------------------ the probe's logic with a fake registry
INSTALL = "C:\\Users\\u\\AppData\\Local\\" + PRODUCT


def _entry(publisher=PUBLISHER, product=PRODUCT, where=None, path="HKCU\\x\\" + PRODUCT):
    return (path, product, publisher, (where if where is not None else f'"{INSTALL}"|"{INSTALL}\\uninstall.exe"|').lower())


def test_the_installed_identity_is_picked_from_the_entry_of_the_install_folder():
    other = _entry("Igor Pavlov", "7-Zip", "c:\\program files\\7-zip|", "HKLM\\7zip")
    assert probe.pick_installed_identity([other, _entry()], INSTALL, PRODUCT) == (PUBLISHER, PRODUCT, "the installed product's own Uninstall entry HKCU\\x\\" + PRODUCT)
    # an MSI entry without a location is found by the product name
    assert probe.pick_installed_identity([other, _entry(where="")], "C:\\Program Files\\Elsewhere", PRODUCT)[:2] == (PUBLISHER, PRODUCT)
    # two different identities for one folder, or none, is an error that shows what was found
    with pytest.raises(RuntimeError, match="exactly one"):
        probe.pick_installed_identity([_entry(), _entry("Someone Else", PRODUCT, path="HKLM\\y")], INSTALL, PRODUCT)
    with pytest.raises(RuntimeError, match="exactly one"):
        probe.pick_installed_identity([other], INSTALL, PRODUCT)
    with pytest.raises(RuntimeError, match="empty Publisher"):
        probe.pick_installed_identity([_entry(publisher="")], INSTALL, PRODUCT)


class FakeRegistry:
    """HKCU as a dict: key path -> (default, value names, subkey names); a path in `broken` raises OSError `flaky` times before it answers."""

    def __init__(self, keys, flaky=0, broken=()):
        self.keys, self.flaky, self.broken, self.calls = dict(keys), flaky, set(broken), 0

    def read(self, path):
        self.calls += 1
        if path in self.broken and self.flaky > 0:
            self.flaky -= 1
            raise OSError(1018, "marked for deletion")
        return self.keys.get(path)


def _registry(monkeypatch, keys, uninstall=None, **kw):
    fake = FakeRegistry(keys, **kw)
    monkeypatch.setattr(probe, "_read_key", fake.read)
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    monkeypatch.setattr(probe, "_uninstall_entries", lambda: uninstall if uninstall is not None else [_entry()])
    monkeypatch.setattr(probe, "RESULTS", [])
    monkeypatch.setattr(probe, "OBSERVATIONS", [])
    r = probe.Registry("nsis")
    r.on, r.conf = True, (PUBLISHER, PRODUCT)
    r._names(PUBLISHER, PRODUCT)
    return r, fake


def _failed():
    return [x["check"] for x in probe.RESULTS if x["status"] == "fail"]


def test_removed_passes_when_the_keys_are_gone_and_fails_on_a_leftover(monkeypatch):
    r, _ = _registry(monkeypatch, {})
    r.seen = True
    r.removed(INSTALL, wait=0)
    assert _failed() == []
    r, _ = _registry(monkeypatch, {r.key: (INSTALL, [], []), r.vendor: (None, [], [PRODUCT])})
    r.seen = True
    r.removed(INSTALL, wait=0)
    assert any("is gone" in c and PRODUCT in c for c in _failed())


def test_removed_never_passes_vacuously(monkeypatch):
    r, _ = _registry(monkeypatch, {})
    r.removed(INSTALL, wait=0)
    assert any("not vacuous" in c for c in _failed())


def test_removed_applies_the_vendor_rule(monkeypatch):
    r, _ = _registry(monkeypatch, {})
    r.seen = True
    for vendor, expect_fail in ((None, False), ((None, [], []), True), ((None, [], ["Sibling"]), False), ((None, ["setting"], []), False)):
        fake_keys = {} if vendor is None else {r.vendor: vendor}
        monkeypatch.setattr(probe, "_read_key", FakeRegistry(fake_keys).read)
        probe.RESULTS.clear()
        r.removed(INSTALL, wait=0)
        assert any("holds something else" in c for c in _failed()) == expect_fail, vendor


def test_a_key_marked_for_deletion_is_retried_not_reported_as_an_error(monkeypatch):
    r, fake = _registry(monkeypatch, {}, flaky=3, broken=["Software\\" + PUBLISHER + "\\" + PRODUCT])
    r.seen = True
    r.removed(INSTALL, wait=0)
    assert _failed() == [] and fake.flaky == 0                              # three transient OSErrors, then "gone"
    r, fake = _registry(monkeypatch, {}, flaky=99, broken=["Software\\" + PUBLISHER + "\\" + PRODUCT])
    r.seen = True
    r.removed(INSTALL, wait=0)
    assert any("is gone" in c for c in _failed())                           # never readable: not "gone"


def test_installed_uses_the_installed_identity_and_a_mismatch_with_the_config_fails_with_both_shown(monkeypatch):
    key = "Software\\" + PUBLISHER + "\\" + PRODUCT
    r, _ = _registry(monkeypatch, {key: (INSTALL, [], [])})
    r.installed("candidate", INSTALL)
    assert _failed() == [] and r.seen
    # the installed product says another publisher than the checkout's tauri.conf.json: a failed check showing both
    r, _ = _registry(monkeypatch, {"Software\\Other Co\\" + PRODUCT: (INSTALL, [], [])}, uninstall=[_entry("Other Co")])
    r.installed("candidate", INSTALL)
    failed = [x for x in probe.RESULTS if x["status"] == "fail"]
    assert len(failed) == 1 and "equals tauri.conf.json" in failed[0]["check"]
    assert "Other Co" in failed[0]["detail"] and PUBLISHER in failed[0]["detail"] and "Uninstall entry" in failed[0]["detail"]
    assert r.seen                                                           # the key of what was installed is the one looked at


def test_the_previous_version_is_checked_with_its_own_identity_and_never_marks_the_candidate_seen(monkeypatch):
    r, _ = _registry(monkeypatch, {"Software\\Old Publisher\\Old Product": (INSTALL, [], [])}, uninstall=[_entry("Old Publisher", "Old Product")])
    r.installed("previous install", INSTALL, previous=True)
    assert _failed() == [] and not r.seen
    assert (r.publisher, r.product) == (PUBLISHER, PRODUCT)                  # the candidate's names are untouched
