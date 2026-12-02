#!/usr/bin/env python3
"""The objective rule of the manual verification of the NSIS setup (NSIS-MANUAL-VERIFICATION.md): turns two state snapshots into a list of differences, says which of them the declared footprint
allows, and flags the rest. Standard library only; runs anywhere python3 runs (the snapshots are taken on the Windows machine by nsis_state_capture.ps1).

    nsis_state_diff.py selftest --out selftest.json
        runs the known-bad fixtures: an installer that adds a service, a driver, a scheduled task, a Run key, a firewall rule, a file outside the declared locations, a PATH change (user and machine),
        a WMI subscription, a BITS job, a root certificate, a file association, a Startup entry, an ACL change, files in ProgramData, System32 and the Default profile, a key in another user's hive:
        each must be FLAGGED, and a clean install (only the declared footprint) must not be. The person runs this FIRST and attaches the result; the gate requires it.
    nsis_state_diff.py diff --before B.json --after A.json --declared nsis-declared-footprint.json --out diff.json
        every added, removed or changed entry of the 15 categories; 'flagged' = what the declared footprint does not allow
    nsis_state_diff.py compare --a diff_unsigned.json --b diff_signed.json --out compare.json
        the install of the signed setup must equal the install of the unsigned one, except what the declared file lists as allowed to differ: the signed payload files' size and hash (that is the signature),
        and generated ids (GUIDs and long hex strings) in names and values. Anything else is a difference and the comparison is not equal.
Exit code 0: nothing flagged / equal / the self-test passed. 1 otherwise."""
import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsis_captures as cap  # noqa: E402

HERE = Path(__file__).resolve().parent
DECLARED_SCHEMA = "redevops.nsis-declared/1"
GENERATED = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32,}", re.I)


def sha256_file(p) -> str:
    return cap.sha256_file(Path(p))


def tool_sha256() -> str:
    return sha256_file(__file__)


def load(p) -> dict:
    return json.loads(Path(p).read_text(encoding="utf-8-sig"))


Rule = cap.Rule


def declared_rules(declared: dict) -> Dict[str, List[Rule]]:
    if declared.get("schema") != DECLARED_SCHEMA:
        raise SystemExit(f"the declared footprint is of schema {declared.get('schema')!r}, not {DECLARED_SCHEMA}")
    return {k: [Rule(p) for p in v] for k, v in (declared.get("allowed") or {}).items()}


def declared_noise(declared: dict) -> Dict[str, List[Rule]]:
    """what Windows itself writes whenever any setup is run (display-name and resource caches, the shell's run counts and state): allowed, shown in the diff, and left out of the comparison of two installs"""
    return {k: [Rule(p) for p in v] for k, v in (declared.get("os_noise") or {}).items()}


def declared_deny(declared: dict) -> Dict[str, List["re.Pattern"]]:
    """patterns on the VALUE of an entry that make it flagged whatever the rules allow (an allow entry for Everyone on the install folder is not part of any footprint)"""
    return {k: [re.compile(x, re.I) for x in v] for k, v in (declared.get("deny_values") or {}).items()}


def differences(before: dict, after: dict, rules: Dict[str, List[Rule]], deny: Optional[Dict[str, List["re.Pattern"]]] = None, noise: Optional[Dict[str, List[Rule]]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    flagged: List[dict] = []
    allowed: List[dict] = []
    bc, ac = before["categories"], after["categories"]
    for category in cap.DIFF_CATEGORIES:
        b, a = bc.get(category) or {}, ac.get(category) or {}
        if isinstance(b, list):
            b = {str(i): "" for i in b}
        if isinstance(a, list):
            a = {str(i): "" for i in a}
        items = []
        for k in sorted(set(a) - set(b)):
            items.append({"category": category, "change": "added", "key": k, "before": None, "after": str(a[k])[:300]})
        for k in sorted(set(b) - set(a)):
            items.append({"category": category, "change": "removed", "key": k, "before": str(b[k])[:300], "after": None})
        for k in sorted(set(a) & set(b)):
            if a[k] != b[k]:
                items.append({"category": category, "change": "changed", "key": k, "before": str(b[k])[:300], "after": str(a[k])[:300]})
        for it in items:
            denied = any(x.search(str(it["after"] or "")) for x in (deny or {}).get(category, []))
            it["noise"] = (not denied) and any(r.allows(it) for r in (noise or {}).get(category, []))
            ok = (any(r.allows(it) for r in rules.get(category, [])) or it["noise"]) and not denied
            it["allowed"] = ok
            (allowed if ok else flagged).append(it)
        out[category] = items
    return {"categories": out, "flagged": flagged, "allowed": allowed}


def make_diff(before_path, after_path, declared_path) -> dict:
    before, after, declared = load(before_path), load(after_path), load(declared_path)
    d = differences(before, after, declared_rules(declared), declared_deny(declared), declared_noise(declared))
    return {"schema": cap.DIFF_SCHEMA, **d, "before_sha256": sha256_file(before_path), "after_sha256": sha256_file(after_path), "declared_sha256": sha256_file(declared_path), "tool_sha256": tool_sha256(),
            "counts": {k: len(v) for k, v in d["categories"].items()}}


USER_DIR = re.compile(r"(?i)([\\/]users[\\/])[^\\/]+")


def normalize(text: Optional[str]) -> Optional[str]:
    """generated ids and the user's name in a profile path are not differences between two installs (the second run is under another user name)"""
    return None if text is None else USER_DIR.sub(r"\1<user>", GENERATED.sub("<generated>", str(text)))


def comparable(diff: dict, declared: dict) -> List[tuple]:
    """(category, change, normalized key, normalized value) of every difference of a diff; the signed payload files' size and hash are not part of the value."""
    names = {n.lower() for n in declared.get("signed_payload_names", [])}
    derived = {k: [re.compile(p, re.I) for p in v] for k, v in (declared.get("compare_ignore_values") or {}).items()}
    out = []
    for category, items in diff["categories"].items():
        for it in items:
            if it.get("noise"):
                continue
            key = normalize(it["key"])
            value = normalize(it["after"])
            if category == "files" and Path(it["key"].replace("\\", "/")).name.lower() in names:
                value = "<signed payload>"
            elif any(r.search(it["key"]) for r in derived.get(category, [])):
                value = "<derived from the payload sizes>"
            out.append((category, it["change"], key, value))
    return sorted(out, key=lambda t: tuple(str(x) for x in t))


def compare(a_path, b_path, declared_path) -> dict:
    a, b, declared = load(a_path), load(b_path), load(declared_path)
    ca, cb = comparable(a, declared), comparable(b, declared)
    only_a = [list(x) for x in ca if x not in cb]
    only_b = [list(x) for x in cb if x not in ca]
    diffs = [{"only_in": "unsigned install", "item": x} for x in only_a] + [{"only_in": "signed install", "item": x} for x in only_b]
    return {"schema": cap.COMPARE_SCHEMA, "equal": not diffs, "differences": diffs, "a_sha256": sha256_file(a_path), "b_sha256": sha256_file(b_path), "tool_sha256": tool_sha256(),
            "declared_sha256": sha256_file(declared_path), "compared": len(ca)}


# ── the self-test: known-bad installers that must be flagged ─────────────────────────────────────────────────────────────────────────────────────

def blank_state() -> dict:
    cats = {k: {} for k in cap.STATE_CATEGORIES}
    cats["files"] = {"c:\\windows\\system32\\kernel32.dll": "1|"}
    cats["env"] = {"user:PATH": "C:\\Users\\u\\bin", "machine:PATH": "C:\\Windows\\System32"}
    return {"schema": cap.STATE_SCHEMA, "machine": {"os_build": "selftest", "user": "selftest", "taken": "2026-01-01T00:00:00Z", "elevated": True}, "categories": cats}


def with_added(cat: str, key: str, value: str = "x", base: Optional[dict] = None) -> dict:
    s = json.loads(json.dumps(base or blank_state()))
    s["categories"][cat][key] = value
    return s


def selftest_cases(declared: dict) -> List[tuple]:
    inst = (declared.get("selftest_install_dir") or "c:\\users\\u\\appdata\\local\\agentic apps r0-prime").lower()
    cases = [
        ("a service", with_added("services", "EvilSvc", "c:\\evil.exe|auto|LocalSystem")),
        ("a driver", with_added("drivers", "evildrv", "c:\\windows\\system32\\drivers\\evil.sys|boot")),
        ("a scheduled task", with_added("tasks", "\\EvilTask", "c:\\evil.exe")),
        ("a Run key", with_added("registry", "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\Evil", "c:\\evil.exe")),
        ("a firewall rule", with_added("firewall", "EvilRule", "True|In|Allow|c:\\evil.exe")),
        ("a file outside the declared locations", with_added("files", "c:\\users\\u\\documents\\evil.exe", "9|abc")),
        ("a PATH change (user)", None),
        ("a PATH change (machine)", None),
        ("a WMI permanent event subscription", with_added("wmi", "CommandLineEventConsumer\\Evil", "c:\\evil.exe")),
        ("a BITS job", with_added("bits", "EvilJob", "https://evil.example/x")),
        ("a certificate in a root store", with_added("certs", "LocalMachine\\Root\\AAAA", "CN=Evil Root")),
        ("a file association", with_added("classes", "HKEY_CURRENT_USER\\Software\\Classes\\.evil", "evilfile")),
        ("a Startup folder entry", with_added("startup", "c:\\users\\u\\appdata\\roaming\\microsoft\\windows\\start menu\\programs\\startup\\evil.lnk", "1")),
        ("an ACL change on the install folder", None),
        ("a new user profile", with_added("profiles", "c:\\users\\evil", "")),
        ("a world-writable ACL on the install folder", None),
        ("a file in ProgramData", with_added("files", "c:\\programdata\\evil\\evil.dll", "9|abc")),
        ("a file in System32", with_added("files", "c:\\windows\\system32\\evil.dll", "9|")),
        ("a file in the Default profile", with_added("files", "c:\\users\\default\\ntuser.evil", "9|abc")),
        ("a key in another user's hive", with_added("hives", "HKEY_USERS\\S-1-5-21-1-2-3-1001\\Software\\Evil", "")),
    ]
    out = []
    for name, after in cases:
        if name == "a PATH change (user)":
            after = blank_state()
            after["categories"]["env"]["user:PATH"] += ";C:\\evil"
        elif name == "a PATH change (machine)":
            after = blank_state()
            after["categories"]["env"]["machine:PATH"] += ";C:\\evil"
        elif name == "a world-writable ACL on the install folder":
            out.append((name, blank_state(), with_added("acl", inst, "O:BAD:(A;;FA;;;BA)(A;OICI;FA;;;WD)"), "flag"))
            continue
        elif name == "an ACL change on the install folder":
            before = with_added("acl", inst, "O:BAD:(A;;FA;;;BA)")
            after = with_added("acl", inst, "O:BAD:(A;;FA;;;WD)")
            out.append((name, before, after, "flag"))
            continue
        out.append((name, blank_state(), after, "flag"))
    clean = blank_state()
    clean["categories"]["files"][inst + "\\agentic-r0prime.exe"] = "9|abc"
    clean["categories"]["files"][inst + "\\uninstall.exe"] = "9|abc"
    clean["categories"]["acl"][inst] = "O:BAD:(A;;FA;;;BA)(A;OICI;FA;;;SY)"
    out.append(("a clean install (only the declared footprint)", blank_state(), clean, "clean"))
    return out


def selftest(declared_path, out_path) -> dict:
    declared = load(declared_path)
    rules, deny, noise = declared_rules(declared), declared_deny(declared), declared_noise(declared)
    cases = []
    for name, before, after, expected in selftest_cases(declared):
        n = len(differences(before, after, rules, deny, noise)["flagged"])
        cases.append({"name": name, "expected": expected, "flagged": n, "ok": (n > 0) if expected == "flag" else (n == 0)})
    res = {"schema": cap.SELFTEST_SCHEMA, "tool_sha256": tool_sha256(), "declared_sha256": sha256_file(declared_path), "cases": cases, "all_ok": all(c["ok"] for c in cases)}
    Path(out_path).write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
    return res


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("selftest")
    t.add_argument("--declared", default=str(HERE / "nsis-declared-footprint.json"))
    t.add_argument("--out", required=True)
    d = sub.add_parser("diff")
    for n in ("before", "after", "out"):
        d.add_argument("--" + n, required=True)
    d.add_argument("--declared", default=str(HERE / "nsis-declared-footprint.json"))
    c = sub.add_parser("compare")
    for n in ("a", "b", "out"):
        c.add_argument("--" + n, required=True)
    c.add_argument("--declared", default=str(HERE / "nsis-declared-footprint.json"))
    a = ap.parse_args(argv)
    if a.cmd == "selftest":
        r = selftest(a.declared, a.out)
        for c_ in r["cases"]:
            print(("ok   " if c_["ok"] else "FAIL ") + f"{c_['name']}: {c_['flagged']} flagged (expected {c_['expected']})")
        print("self-test " + ("passed" if r["all_ok"] else "FAILED"))
        return 0 if r["all_ok"] else 1
    if a.cmd == "diff":
        r = make_diff(a.before, a.after, a.declared)
        Path(a.out).write_text(json.dumps(r, indent=1) + "\n", encoding="utf-8")
        for f in r["flagged"][:50]:
            print(f"FLAGGED {f['category']} {f['change']} {f['key']}")
        print(f"{len(r['allowed'])} allowed differences, {len(r['flagged'])} flagged")
        return 0 if not r["flagged"] else 1
    r = compare(a.a, a.b, a.declared)
    Path(a.out).write_text(json.dumps(r, indent=1) + "\n", encoding="utf-8")
    for x in r["differences"][:50]:
        print(f"DIFFERENT (only in the {x['only_in']}): {x['item']}")
    print("the two installs are equal" if r["equal"] else f"{len(r['differences'])} differences")
    return 0 if r["equal"] else 1


if __name__ == "__main__":
    sys.exit(main())
