"""The tools of the manual verification of the NSIS setup (packaging/signing/NSIS-MANUAL-VERIFICATION.md): the diff tool must flag every kind of change it is meant to flag (the positive control the person
runs first), allow only the declared footprint, and compare two installs by the documented rule; the capture script must stay in step with the checks the gate makes of its output."""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsis_manual_fixture as nsf  # noqa: E402

sd, caps = nsf.sd, nsf.caps
REPO = Path(__file__).resolve().parents[1]
DECLARED = json.loads(nsf.DECLARED.read_text())
RULES = sd.declared_rules(DECLARED, "tester")
DENY = sd.declared_deny(DECLARED)
PS1 = (REPO / "packaging" / "signing" / "nsis_state_capture.ps1").read_text()


def run_selftest(tmp_path, declared=nsf.DECLARED):
    return sd.selftest(declared, tmp_path / "selftest.json")


def test_the_self_test_flags_every_known_bad_install_and_not_the_clean_one(tmp_path):
    res = run_selftest(tmp_path)
    assert res["all_ok"] is True
    by = {c["name"]: c for c in res["cases"]}
    for name in caps.SELFTEST_CASES:
        assert by[name]["expected"] == "flag" and by[name]["flagged"] > 0 and by[name]["ok"], name
    clean = by["a clean install (only the declared footprint)"]
    assert clean["expected"] == "clean" and clean["flagged"] == 0
    assert caps.check_selftest(json.loads((tmp_path / "selftest.json").read_text()), sd.tool_sha256()) is None


def test_the_self_test_covers_exactly_the_cases_the_gate_requires(tmp_path):
    res = run_selftest(tmp_path)
    assert {c["name"] for c in res["cases"] if c["expected"] == "flag"} == set(caps.SELFTEST_CASES)


@pytest.mark.parametrize("category", ["files", "registry"])
def test_a_footprint_that_allows_everything_in_a_category_makes_the_self_test_fail_so_the_positive_control_has_teeth(tmp_path, category):
    lax = copy.deepcopy(DECLARED)
    lax["allowed"][category] = [".*"]
    path = tmp_path / "lax.json"
    path.write_text(json.dumps(lax))
    res = sd.selftest(path, tmp_path / "out.json")
    clean = next(c for c in res["cases"] if c["expected"] == "clean")
    flagged_cases = [c for c in res["cases"] if c["expected"] == "flag" and not c["ok"]]
    assert (flagged_cases or not clean["ok"]) and res["all_ok"] is False, category


def test_the_self_test_made_for_another_tool_is_refused_by_the_gate_check(tmp_path):
    res = run_selftest(tmp_path)
    assert caps.check_selftest(res, "0" * 64) is not None


def state_pair(user="tester"):
    before = nsf.base_state(user=user)
    return before, nsf.installed(before, user=user, payload="signed")


def test_an_allow_entry_for_everyone_on_the_install_folder_is_flagged_whatever_the_rules_allow(tmp_path):
    lax = copy.deepcopy(DECLARED)
    lax["allowed"]["acl"] = [".*"]
    path = tmp_path / "lax.json"
    path.write_text(json.dumps(lax))
    res = sd.selftest(path, tmp_path / "o.json")
    by = {c["name"]: c for c in res["cases"]}
    assert by["a world-writable ACL on the install folder"]["ok"] and by["an ACL change on the install folder"]["ok"]      # the value rules still flag them
    assert not by["a mimic: an ACL entry on another user's install folder"]["ok"] and res["all_ok"] is False              # a lax ACL rule is caught by the mimic cases
    before, after = state_pair()
    d = "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime"
    for ace in ("(A;OICI;FA;;;WD)", "(A;OICI;FA;;;AN)", "(A;OICI;FA;;;AU)", "(A;OICI;FA;;;BU)"):
        after["categories"]["acl"][d] = "O:BAD:(A;;FA;;;BA)" + ace
        assert sd.differences(before, after, sd.declared_rules(lax), DENY)["flagged"], ace
    after["categories"]["acl"][d] = "O:BAD:(A;;FA;;;BA)(A;OICI;FA;;;SY)"
    assert sd.differences(before, after, RULES, DENY)["flagged"] == [] or all(f["category"] != "acl" for f in sd.differences(before, after, RULES, DENY)["flagged"])


def test_a_clean_install_is_all_allowed_and_nothing_is_flagged():
    before, after = state_pair()
    d = sd.differences(before, after, RULES, DENY)
    assert d["flagged"] == [] and len(d["allowed"]) >= 6


@pytest.mark.parametrize("category,key,value", [
    ("services", "evilsvc", "x"), ("drivers", "evildrv", "x"), ("tasks", "\\evil", "x"), ("registry", "hkcu\\software\\microsoft\\windows\\currentversion\\run\\evil", "x"),
    ("firewall", "evilrule", "x"), ("files", "c:\\programdata\\evil.dll", "1|"), ("files", "c:\\windows\\system32\\evil.dll", "1|"), ("env", "machine:PATH", "c:\\evil"), ("env", "user:PATH", "c:\\evil"),
    ("wmi", "CommandLineEventConsumer\\evil", "x"), ("bits", "guid", "x"), ("certs", "LocalMachine\\Root\\" + "f" * 40, "CN=Evil"), ("classes", ".evil", "evilfile"),
    ("startup", "c:\\users\\tester\\startup\\evil.lnk", "1"), ("acl", "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime", "O:BAG:DUD:(A;;FA;;;WD)"), ("hives", "HKEY_USERS\\S-1-5-21-9-9-9-1002", ""),
    ("profiles", "c:\\users\\evil", ""),
])
def test_each_category_flags_an_addition_the_footprint_does_not_allow(category, key, value):
    before, after = state_pair()
    after["categories"][category][key] = value
    flagged = sd.differences(before, after, RULES, DENY)["flagged"]
    assert any(f["category"] == category and f["key"] == key for f in flagged), (category, key)


def test_a_removal_and_a_change_are_differences_too():
    before, after = state_pair()
    del after["categories"]["services"]["svc0"]
    after["categories"]["firewall"]["rule0"] = "False|Inbound|Block|changed"
    after["categories"]["files"]["c:\\windows\\system32\\f1.dll"] = "1|a-replaced-system-file"
    after["categories"]["registry"]["hklm\\software\\vendor\\k1\\v"] = "changed"
    flagged = {(f["category"], f["change"]) for f in sd.differences(before, after, RULES, DENY)["flagged"]}
    assert ("services", "removed") in flagged and ("firewall", "changed") in flagged and ("files", "changed") in flagged and ("registry", "changed") in flagged


def test_a_rule_limited_to_additions_does_not_allow_a_removal():
    rules = {"acl": [sd.Rule("added::agentic apps r0-prime$")], "files": [], "registry": [], "services": [], "drivers": [], "tasks": [], "firewall": [], "env": [], "wmi": [], "bits": [], "certs": [],
             "classes": [], "hives": [], "profiles": [], "startup": []}
    before, after = state_pair()
    d = "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime"
    assert sd.Rule("added::x$").allows({"change": "added", "key": "x"}) and not sd.Rule("added::x$").allows({"change": "removed", "key": "x"})
    flagged = sd.differences(after, before, {**rules, "files": [sd.Rule(".*")], "registry": [sd.Rule(".*")]})["flagged"]          # the uninstall direction: the ACL entry is REMOVED
    assert any(f["category"] == "acl" and f["change"] == "removed" and f["key"] == d for f in flagged)


def test_the_uninstall_that_leaves_nothing_flags_nothing_and_one_that_leaves_a_service_is_flagged():
    before, after = state_pair()
    assert sd.differences(before, copy.deepcopy(before), RULES, DENY)["flagged"] == []
    left = copy.deepcopy(before)
    left["categories"]["services"]["leftover"] = "x"
    assert sd.differences(before, left, RULES, DENY)["flagged"]


def make(tmp_path, name, doc):
    p = tmp_path / name
    p.write_text(json.dumps(doc))
    return p


def diffs_of(tmp_path, a, b, name):
    pb, pa = make(tmp_path, name + "-b.json", a), make(tmp_path, name + "-a.json", b)
    return make(tmp_path, name + ".json", sd.make_diff(pb, pa, nsf.DECLARED))


def test_two_installs_that_differ_only_by_the_signature_a_generated_id_and_the_user_name_are_equal(tmp_path):
    b1 = nsf.base_state()
    b2 = nsf.base_state(user="other")
    u = diffs_of(tmp_path, b1, nsf.installed(b1, payload="unsigned"), "u")
    after = nsf.installed(b2, user="other", payload="signed")
    after["categories"]["registry"]["HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\installid"] = "0123456789abcdef0123456789abcdef"
    u2 = nsf.installed(b1, payload="unsigned")
    u2["categories"]["registry"]["HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\installid"] = "fedcba9876543210fedcba9876543210"
    u = diffs_of(tmp_path, b1, u2, "u2")
    s = diffs_of(tmp_path, b2, after, "s")
    res = sd.compare(u, s, nsf.DECLARED)
    assert res["equal"] is True and res["differences"] == []


@pytest.mark.parametrize("name,change", [
    ("an extra registry value", lambda a: a["categories"]["registry"].update({"HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\extra": "1"})),
    ("an extra file", lambda a: a["categories"]["files"].update({"c:\\users\\tester\\appdata\\local\\agentic apps r0-prime\\extra.dll": "10|" + "d" * 10})),
    ("another content of a file that is not a signed payload", lambda a: a["categories"]["files"].update({"c:\\users\\tester\\appdata\\local\\agentic apps r0-prime\\resources.pak": "120|" + "e" * 10})),
    ("a different registry value", lambda a: a["categories"]["registry"].update({"HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\installdir": "c:\\elsewhere"})),
])
def test_two_installs_that_differ_in_anything_else_are_not_equal(tmp_path, name, change):
    b = nsf.base_state()
    u = diffs_of(tmp_path, b, nsf.installed(b, payload="unsigned"), "u")
    signed = nsf.installed(b, payload="signed")
    change(signed)
    s = diffs_of(tmp_path, b, signed, "s")
    res = sd.compare(u, s, nsf.DECLARED)
    assert res["equal"] is False and res["differences"], name


def test_the_command_line_exit_codes_and_files(tmp_path, capsys):
    b = nsf.base_state()
    paths = {k: make(tmp_path, k + ".json", v) for k, v in {"b": b, "u": nsf.installed(b, payload="unsigned"), "s": nsf.installed(b, payload="signed")}.items()}
    assert sd.main(["selftest", "--out", str(tmp_path / "st.json")]) == 0
    assert sd.main(["diff", "--before", str(paths["b"]), "--after", str(paths["s"]), "--out", str(tmp_path / "d.json")]) == 0
    evil = nsf.installed(b, payload="signed")
    evil["categories"]["services"]["evil"] = "x"
    paths["e"] = make(tmp_path, "e.json", evil)
    assert sd.main(["diff", "--before", str(paths["b"]), "--after", str(paths["e"]), "--out", str(tmp_path / "de.json")]) == 1
    assert "FLAGGED services added evil" in capsys.readouterr().out
    assert sd.main(["diff", "--before", str(paths["b"]), "--after", str(paths["u"]), "--out", str(tmp_path / "du.json")]) == 0
    assert sd.main(["compare", "--a", str(tmp_path / "du.json"), "--b", str(tmp_path / "d.json"), "--out", str(tmp_path / "c.json")]) == 0
    assert sd.main(["compare", "--a", str(tmp_path / "du.json"), "--b", str(tmp_path / "de.json"), "--out", str(tmp_path / "c2.json")]) == 1
    for f in ("d.json", "du.json", "c.json", "st.json"):
        doc = json.loads((tmp_path / f).read_text())
        assert doc["schema"] in (caps.DIFF_SCHEMA, caps.COMPARE_SCHEMA, caps.SELFTEST_SCHEMA)


def test_the_declared_footprint_is_well_formed_and_is_not_a_wildcard():
    assert DECLARED["schema"] == sd.DECLARED_SCHEMA
    assert set(DECLARED["allowed"]) <= set(caps.STATE_CATEGORIES)
    for cat, patterns in DECLARED["allowed"].items():
        for p in patterns:
            r = sd.Rule(p)
            assert r.pattern.pattern not in (".*", ".+", "") and not r.pattern.fullmatch("a"), (cat, p)
    assert DECLARED["allowed_child_processes"] == [] and set(DECLARED["signed_payload_names"]) == {"agentic-r0prime.exe", "redevops-sidecar.exe", "rails-mcp.exe", "uninstall.exe"}
    assert not any(n in DECLARED["allowed_child_processes"] for n in caps.PROHIBITED_PROCESSES)


# ── the capture script and the gate agree ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_capture_script_writes_the_schemas_and_categories_the_gate_reads():
    for schema in (caps.STATE_SCHEMA, caps.IDENTITY_SCHEMA, caps.NETWORK_SCHEMA):
        assert f"'{schema}'" in PS1, schema
    for cat in caps.STATE_CATEGORIES:
        assert f"'{cat}'" in PS1 or f"$c.{cat}" in PS1, cat
    for field in ("os_build", "user", "elevated", "taken", "unexpected_remote", "samples", "seconds", "connections", "processes", "timestamped", "signer", "status"):
        assert field in PS1, field


def test_the_capture_script_does_not_change_the_machine():
    for banned in ("Set-ItemProperty", "New-Item ", "Remove-Item", "Set-Content -LiteralPath $p", "Set-NetFirewall", "New-Service", "Stop-Service", "Start-Service", "Register-ScheduledTask", "sc.exe", "reg add", "reg delete"):
        assert banned not in PS1, banned
    assert "Set-Content -LiteralPath $Out" in PS1


def test_the_capture_script_has_no_variable_followed_by_a_colon_in_a_string():
    """PowerShell reads "$name: text" as a drive-qualified variable and stops: a parse failure that only shows on Windows"""
    for lineno, line in enumerate(PS1.splitlines(), 1):
        for m in re.finditer(r'"[^"\n]*"', line):
            assert not re.search(r"\$(?!env:|script:|global:|local:|private:|using:)\w+:(?!:)", m.group(0)), (lineno, line)


def test_the_capture_script_headers_say_which_user_context_it_expects():
    head = "\n".join(PS1.splitlines()[:12])
    assert "elevated" in head.lower() and "standard" in head.lower()


def test_what_windows_itself_writes_is_allowed_shown_and_left_out_of_the_comparison(tmp_path):
    b = nsf.base_state()
    u_after = nsf.installed(b, payload="unsigned")
    u_after["categories"]["registry"]["HKEY_CURRENT_USER\\Software\\Classes\\Local Settings\\MuiCache\\28c\\52C64B7E\\C:\\x\\setup.exe.FriendlyAppName"] = "Setup"
    s_after = nsf.installed(b, payload="signed")                         # a second run: the cache is already populated
    u = diffs_of(tmp_path, b, u_after, "u")
    s = diffs_of(tmp_path, b, s_after, "s")
    du = json.loads(u.read_text())
    noise = [i for i in du["allowed"] if i.get("noise")]
    assert noise and du["flagged"] == []                                   # shown, allowed
    assert sd.compare(u, s, nsf.DECLARED)["equal"] is True                  # and not part of the comparison


def test_noise_is_never_allowed_outside_the_patterns_the_footprint_names():
    before, after = state_pair()
    after["categories"]["registry"]["HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\Evil"] = "x"
    after["categories"]["services"]["evil"] = "x"
    flagged = {(f["category"], f["key"]) for f in sd.differences(before, after, RULES, DENY, sd.declared_noise(DECLARED, "tester"))["flagged"]}
    assert ("registry", "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\Evil") in flagged and ("services", "evil") in flagged


def test_the_estimated_size_of_the_uninstall_entry_differs_by_the_signature_and_is_left_out_of_the_comparison_but_its_key_is_not(tmp_path):
    b = nsf.base_state()
    key = "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Agentic Apps R0-prime\\EstimatedSize"
    u_after, s_after = nsf.installed(b, payload="unsigned"), nsf.installed(b, payload="signed")
    u_after["categories"]["registry"][key] = "48923"
    s_after["categories"]["registry"][key] = "48946"
    assert sd.compare(diffs_of(tmp_path, b, u_after, "u"), diffs_of(tmp_path, b, s_after, "s"), nsf.DECLARED)["equal"] is True
    del s_after["categories"]["registry"][key]
    assert sd.compare(diffs_of(tmp_path, b, u_after, "u2"), diffs_of(tmp_path, b, s_after, "s2"), nsf.DECLARED)["equal"] is False
    near = key + "Evil"                                                                       # a value whose name only starts like the derived one is compared
    s_after["categories"]["registry"][key] = "48946"
    u_after["categories"]["registry"][near], s_after["categories"]["registry"][near] = "1", "2"
    assert sd.compare(diffs_of(tmp_path, b, u_after, "u4"), diffs_of(tmp_path, b, s_after, "s4"), nsf.DECLARED)["equal"] is False
    del u_after["categories"]["registry"][near], s_after["categories"]["registry"][near]
    other = "HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\EstimatedSize"
    s_after["categories"]["registry"][other] = "1"
    u_after["categories"]["registry"][other] = "2"
    s_after["categories"]["registry"][key] = "48946"
    assert sd.compare(diffs_of(tmp_path, b, u_after, "u3"), diffs_of(tmp_path, b, s_after, "s3"), nsf.DECLARED)["equal"] is False       # only the Uninstall entry's value is derived


# ── B1: every pattern is a full-path match bound to the installing user ──────────────────────────────────────────────────────────────────────────

def flagged_keys(category, key, value="9|a", user="tester", change="added", footprint=None):
    before, after = state_pair(user)
    if category == "acl":
        after["categories"]["acl"].clear()
    after["categories"][category][key] = value
    foot = footprint or DECLARED
    d = sd.differences(before, after, sd.declared_rules(foot, user), sd.declared_deny(foot), sd.declared_noise(foot, user))
    return [f["key"] for f in d["flagged"]]


@pytest.mark.parametrize("category,key", [
    ("files", "c:\\windows\\system32\\appdata\\local\\agentic apps r0-prime\\evil.dll"),                                       # the reviewer's five
    ("files", "c:\\users\\victim\\appdata\\local\\agentic apps r0-prime\\evil.exe"),
    ("files", "c:\\windows\\system32\\microsoft\\edgewebview\\evil.dll"),
    ("files", "c:\\programdata\\x\\appdata\\roaming\\microsoft\\windows\\start menu\\programs\\agentic apps r0-prime\\evil.exe"),
    ("acl", "c:\\programdata\\x\\agentic apps r0-prime"),
    ("files", "C:\\USERS\\VICTIM\\APPDATA\\LOCAL\\AGENTIC APPS R0-PRIME\\EVIL.EXE"),                                             # case variant
    ("files", "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime-evil\\x.dll"),                                         # trailing segments
    ("files", "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime.evil\\x.dll"),
    ("files", "c:\\users\\tester\\appdata\\roaming\\microsoft\\windows\\start menu\\programs\\agentic apps r0-prime-evil.lnk"),
    ("files", "c:\\users\\tester2\\appdata\\local\\agentic apps r0-prime\\evil.exe"),                                          # a user whose name starts like the installing user's
    ("acl", "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime-evil"),
    ("acl", "c:\\users\\victim\\appdata\\local\\agentic apps r0-prime"),
    ("registry", "HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC Evil\\x"),
    ("registry", "HKEY_CURRENT_USER\\Software\\Evil\\ReDevOps.io LLC\\x"),
])
def test_b1_a_path_that_only_looks_like_a_declared_location_is_flagged(category, key):
    assert key in flagged_keys(category, key), (category, key)


@pytest.mark.parametrize("category,key", [
    ("files", "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime\\sub\\a.dll"),
    ("files", "C:\\Users\\Tester\\AppData\\Local\\Agentic Apps R0-prime\\a.dll"),
    ("files", "c:\\users\\tester\\appdata\\roaming\\microsoft\\windows\\start menu\\programs\\agentic apps r0-prime.lnk"),
    ("files", "c:\\program files (x86)\\microsoft\\edgewebview\\application\\x.dll"),
    ("acl", "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime"),
    ("registry", "HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\(default)"),
])
def test_b1_the_declared_locations_of_the_installing_user_are_allowed(category, key):
    assert key not in flagged_keys(category, key)


def test_b1_a_rule_matches_the_whole_key_and_the_user_in_it_is_the_installing_users():
    r = caps.Rule(r"added::[a-z]:\\users\\{user}\\x(\\.*)?", user="Tester")
    assert r.allows({"change": "added", "key": "c:\\users\\tester\\x\\y"}) and r.allows({"change": "added", "key": "C:\\Users\\TESTER\\X"})
    assert not r.allows({"change": "added", "key": "c:\\users\\tester\\xy"}) and not r.allows({"change": "added", "key": "d:\\prefix c:\\users\\tester\\x"})
    assert not r.allows({"change": "added", "key": "c:\\users\\other\\x"}) and not r.allows({"change": "changed", "key": "c:\\users\\tester\\x"})
    assert not caps.Rule(r"[a-z]:\\users\\{user}\\x").allows({"change": "added", "key": "c:\\users\\\\x"})          # no user known: the per-user patterns match nothing


def test_b1_every_allowed_pattern_of_the_footprint_is_anchored():
    for part in ("allowed", "os_noise", "allowed_leftovers"):
        for cat, patterns in DECLARED.get(part, {}).items():
            for p in patterns:
                body = p.split("::", 1)[-1]
                assert not body.startswith("\\\\") and body not in ("", ".*"), (part, cat, p)
                if cat in ("files", "acl"):
                    assert body.startswith("[a-z]:\\\\"), (part, cat, p)


def test_b1_the_second_runs_user_binds_the_patterns_to_that_user():
    other = nsf.base_state(user="other")
    after = nsf.installed(other, user="other", payload="signed")
    pb, pa = tmp_pair = None, None
    d = sd.differences(other, after, sd.declared_rules(DECLARED, "other"), sd.declared_deny(DECLARED), sd.declared_noise(DECLARED, "other"))
    assert d["flagged"] == []
    d = sd.differences(other, after, sd.declared_rules(DECLARED, "tester"), sd.declared_deny(DECLARED), sd.declared_noise(DECLARED, "tester"))
    assert d["flagged"]                                                             # the same files are flagged when they are another user's


# ── S2: what no footprint can allow ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

def permissive(*categories):
    f = copy.deepcopy(DECLARED)
    for c in categories or sd.cap.DIFF_CATEGORIES:
        f["allowed"][c] = [".*"]
        f.setdefault("os_noise", {})[c] = [".*"]
    f["deny_values"] = {}
    return f


HARD_KEYS = [
    ("files", "c:\\windows\\system32\\drivers\\evil.sys"), ("files", "c:\\windows\\tasks\\evil.job"), ("files", "c:\\windows\\system32\\tasks\\evil"),
    ("files", "c:\\users\\tester\\appdata\\roaming\\microsoft\\windows\\start menu\\programs\\startup\\evil.lnk"),
    ("registry", "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon\\Shell"),
    ("registry", "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Run\\Evil"),
    ("registry", "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\RunOnce\\Evil"),
    ("registry", "HKEY_LOCAL_MACHINE\\SOFTWARE\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Run\\Evil"),
    ("registry", "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Image File Execution Options\\a.exe\\Debugger"),
    ("registry", "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Windows\\AppInit_DLLs"),
    ("registry", "HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Services\\evil\\ImagePath"),
    ("registry", "HKEY_CURRENT_USER\\Software\\Classes\\*\\shellex\\ContextMenuHandlers\\evil"),
    ("registry", "HKEY_CURRENT_USER\\Software\\Classes\\CLSID\\{1234}\\InprocServer32"),
    ("registry", "HKEY_CURRENT_USER\\Software\\Classes\\.evil\\"),
    ("registry", "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Active Setup\\Installed Components\\{x}\\StubPath"),
    ("services", "evilsvc"), ("drivers", "evildrv"), ("tasks", "\\evil"), ("firewall", "evilrule"), ("env", "machine:PATH2"), ("wmi", "CommandLineEventConsumer\\evil"), ("bits", "job"),
    ("certs", "LocalMachine\\Root\\ff"), ("classes", ".evil"), ("hives", "HKEY_USERS\\S-1-5-21-9"), ("profiles", "c:\\users\\evil"), ("startup", "c:\\x"),
]


@pytest.mark.parametrize("category,key", HARD_KEYS)
def test_s2_a_footprint_that_allows_everything_still_flags_the_persistence_and_privilege_locations(category, key):
    f = permissive()
    assert key in flagged_keys(category, key, footprint=f), (category, key)
    d = sd.differences(*state_pair(), sd.declared_rules(f, "tester"), None, sd.declared_noise(f, "tester"))
    assert all(not i["allowed"] for i in d["flagged"])


def test_s2_the_self_test_of_a_footprint_that_allows_those_locations_still_passes_because_the_tool_enforces_them(tmp_path):
    for cats in (("files",), ("registry",), ("services", "drivers", "tasks", "firewall", "env", "wmi", "bits", "certs", "classes", "hives", "profiles", "startup")):
        path = tmp_path / "lax.json"
        path.write_text(json.dumps(permissive(*cats)))
        res = sd.selftest(path, tmp_path / "o.json")
        hard = [c for c in res["cases"] if "flagged anyway" in c["name"]]
        assert hard and all(c["ok"] for c in hard), cats


BITS_PATH = "c:\\windows\\system32\\svchost.exe -k netsvcs -p"


def bits_diff(before_value, after_value, user="tester"):
    before, after = state_pair(user)
    if before_value is not None:
        before["categories"]["services"]["BITS"] = before_value
    if after_value is not None:
        after["categories"]["services"]["BITS"] = after_value
    return sd.differences(before, after, RULES, DENY, sd.declared_noise(DECLARED, "tester"))


@pytest.mark.parametrize("name,b,a,flagged", [
    ("the path changed", BITS_PATH + "|Manual|LocalSystem", "c:\\evil.exe|Manual|LocalSystem", True),
    ("the path changed and the mode too", BITS_PATH + "|Manual|LocalSystem", "c:\\evil.exe|Auto|LocalSystem", True),
    ("the account changed", BITS_PATH + "|Manual|LocalSystem", BITS_PATH + "|Manual|NT AUTHORITY\\NetworkService", True),
    ("the path and the account changed", BITS_PATH + "|Manual|LocalSystem", "c:\\evil.exe|Manual|.\\attacker", True),
    ("the mode changed to a value that is not on the list", BITS_PATH + "|Manual|LocalSystem", BITS_PATH + "|Disabled|LocalSystem", True),
    ("the mode changed to Boot", BITS_PATH + "|Manual|LocalSystem", BITS_PATH + "|Boot|LocalSystem", True),
    ("the mode changed from a value that is not on the list", BITS_PATH + "|System|LocalSystem", BITS_PATH + "|Manual|LocalSystem", True),
    ("the entry is not three fields", "x", "changed", True),
    ("an extra field is smuggled in", BITS_PATH + "|Manual|LocalSystem", BITS_PATH + "|Manual|LocalSystem|c:\\evil.exe", True),
    ("an empty path", "|Manual|LocalSystem", "|Auto|LocalSystem", True),
    ("the entry was added", None, BITS_PATH + "|Manual|LocalSystem", True),
    ("the entry was removed", BITS_PATH + "|Manual|LocalSystem", None, True),
    ("the mode changed to a known value", BITS_PATH + "|Manual|LocalSystem", BITS_PATH + "|Auto|LocalSystem", False),
    ("the mode changed back to Manual, spelt in capitals", BITS_PATH + "|AUTO|LocalSystem", BITS_PATH + "|MANUAL|LocalSystem", False),
    ("the mode changed to a delayed start", BITS_PATH + "|Manual|LocalSystem", BITS_PATH + "|Auto Delayed|LocalSystem", False),
])
def test_s2_the_bits_carve_out_is_only_a_change_of_the_start_mode_between_known_values(name, b, a, flagged):
    d = bits_diff(b, a)
    assert bool([f for f in d["flagged"] if f["category"] == "services"]) is flagged, name


def comparison_of_a_bits_change(tmp_path, b, a):
    """the unsigned install changes BITS; the signed one does not: equal only if the change is noise"""
    base = nsf.base_state()
    base["categories"]["services"]["BITS"] = b
    u_after = nsf.installed(base, payload="unsigned")
    u_after["categories"]["services"]["BITS"] = a
    s_after = nsf.installed(base, payload="signed")
    return sd.compare(diffs_of(tmp_path, base, u_after, "u"), diffs_of(tmp_path, base, s_after, "s"), nsf.DECLARED)


@pytest.mark.parametrize("name,a,equal", [
    ("the path changed", "c:\\evil.exe|Manual|LocalSystem", False),
    ("the account changed", BITS_PATH + "|Manual|.\\attacker", False),
    ("the path and the mode changed", "c:\\evil.exe|Auto|LocalSystem", False),
    ("the mode changed to an unknown value", BITS_PATH + "|Disabled|LocalSystem", False),
    ("the mode changed to a known value", BITS_PATH + "|Auto|LocalSystem", True),
])
def test_s2_the_same_narrowed_rule_applies_in_the_comparison_of_two_installs(tmp_path, name, a, equal):
    assert comparison_of_a_bits_change(tmp_path, BITS_PATH + "|Manual|LocalSystem", a)["equal"] is equal, name


def test_s2_the_comparison_does_not_trust_a_noise_flag_the_diff_carries_for_a_service(tmp_path):
    base = nsf.base_state()
    base["categories"]["services"]["BITS"] = BITS_PATH + "|Manual|LocalSystem"
    u_after = nsf.installed(base, payload="unsigned")
    u_after["categories"]["services"]["BITS"] = "c:\\evil.exe|Manual|LocalSystem"
    u = diffs_of(tmp_path, base, u_after, "u")
    doc = json.loads(u.read_text())
    for it in doc["categories"]["services"]:
        it["noise"] = True
    u.write_text(json.dumps(doc))
    s = diffs_of(tmp_path, base, nsf.installed(base, payload="signed"), "s")
    assert sd.compare(u, s, nsf.DECLARED)["equal"] is False


def test_s2_the_builtin_noise_names_only_the_bits_service():
    assert caps.BUILTIN_NOISE == {"services": ["bits"]} and set(caps.BITS_MODES) == {"manual", "auto", "delayed", "auto delayed", "delayed auto"}
    before, after = state_pair()
    before["categories"]["services"]["spooler"] = BITS_PATH + "|Manual|LocalSystem"
    after["categories"]["services"]["spooler"] = BITS_PATH + "|Auto|LocalSystem"
    assert [f["key"] for f in sd.differences(before, after, RULES, DENY)["flagged"]] == ["spooler"]


# ── the floor: paths as the system resolves them, more persistence keys ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key", [
    "\\\\?\\c:\\windows\\system32\\evil.dll", "\\\\.\\c:\\windows\\evil.dll", "c:/windows/system32/evil.dll", "c:\\windows.\\system32\\evil.dll", "c:\\windows \\system32\\evil.dll",
    "c:\\windows\\system32.\\evil.dll", "c:\\winnt\\system32\\evil.dll", "C:\\WinNT\\evil.dll", "c:\\\\windows\\\\evil.dll", "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime\\..\\..\\..\\..\\..\\windows\\evil.dll",
    "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime\\.\\..\\..\\..\\..\\..\\windows\\evil.dll", "c:\\windows\\.\\evil.dll",
])
def test_floor_a_windows_path_in_any_spelling_is_denied_even_by_a_footprint_that_allows_everything(key):
    assert key in flagged_keys("files", key, footprint=permissive())


def test_floor_the_normalization_resolves_what_the_system_resolves():
    assert caps.norm_path("\\\\?\\C:/Windows./System32 \\x") == "c:\\windows\\system32\\x"
    assert caps.norm_path("c:\\a\\b\\..\\c") == "c:\\a\\c" and caps.norm_path("c:\\a\\..\\..\\..\\c") == "c:\\c"
    assert not caps.hard_denied("files", {"change": "added", "key": "c:\\windowsx\\a"}) and not caps.hard_denied("files", {"change": "added", "key": "c:\\users\\u\\windows\\a"})


def test_floor_a_dotdot_that_leaves_the_install_folder_is_not_the_install_folder():
    key = "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime\\..\\..\\evil.exe"
    assert key in flagged_keys("files", key)
    ok = "c:\\users\\tester\\appdata\\local\\agentic apps r0-prime\\sub\\..\\a.dll"
    assert ok not in flagged_keys("files", ok)


@pytest.mark.parametrize("key", [
    "HKEY_CURRENT_USER\\Software\\Classes\\evilfile\\shell\\open\\command\\(default)", "HKEY_CURRENT_USER\\Software\\Classes\\exefile\\shell\\runas\\command\\",
    "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows Defender\\Exclusions\\Paths\\c:\\evil", "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Microsoft\\Windows Defender\\Exclusions\\Paths",
    "HKEY_CURRENT_USER\\Environment\\Path", "HKEY_CURRENT_USER\\Environment\\", "HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\Environment\\Path",
    "HKEY_CURRENT_USER\\Software\\Microsoft\\Command Processor\\AutoRun", "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Command Processor\\AutoRun",
    "HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\BootExecute", "HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\SetupExecute",
    "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\ShellExecuteHooks\\{evil}",
    "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Windows\\Load", "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Windows\\Run",
])
def test_floor_more_persistence_keys_are_denied_even_by_a_footprint_that_allows_everything(key):
    assert key in flagged_keys("registry", key, footprint=permissive())


def test_floor_the_new_self_test_cases_are_in_the_required_list():
    for needle in ("trailing dot", "trailing space", "c:\\winnt", "'..'", "BootExecute", "Defender exclusion", "BITS to be pointed"):
        assert any(needle in c for c in caps.SELFTEST_CASES), needle


def test_s2_noise_in_the_footprint_cannot_hide_a_hard_denied_key():
    f = copy.deepcopy(DECLARED)
    f["os_noise"]["registry"].append(".*")
    key = "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\Evil"
    assert key in flagged_keys("registry", key, footprint=f)
    before, after = state_pair()
    after["categories"]["registry"][key] = "x"
    item = next(i for i in sd.differences(before, after, sd.declared_rules(f, "tester"), None, sd.declared_noise(f, "tester"))["flagged"] if i["key"] == key)
    assert item["noise"] is False and item["allowed"] is False                       # and it is not left out of a comparison as noise
