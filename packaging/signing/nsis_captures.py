#!/usr/bin/env python3
"""What the captures of the manual verification of the NSIS setup must be (NSIS-MANUAL-VERIFICATION.md), shared by the diff tool and the release gate. Standard library only.

A capture is not a name in a record: it is a regular file of a known TYPE, of a minimum size, that parses as that type and holds the minimum a real Windows machine produces. Each of the 14
criteria cites the captures of the types it needs; a criterion that cites a placeholder, or the wrong type, is not accepted."""
import csv
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MAX_CAPTURE_BYTES = 256 * 1024 * 1024
STATE_SCHEMA = "redevops.nsis-state/1"
DIFF_SCHEMA = "redevops.nsis-diff/1"
COMPARE_SCHEMA = "redevops.nsis-compare/1"
SELFTEST_SCHEMA = "redevops.nsis-selftest/1"
NETWORK_SCHEMA = "redevops.nsis-network/1"
IDENTITY_SCHEMA = "redevops.nsis-identity/1"

#: every state snapshot holds these categories, each at least this big (a clean Windows 11 machine has far more; an empty or partial listing is a failed capture, not a clean machine)
STATE_CATEGORIES = {"files": 200, "registry": 100, "services": 10, "drivers": 10, "tasks": 5, "firewall": 10, "env": 5, "wmi": 0, "bits": 0, "certs": 10, "classes": 20, "hives": 1, "profiles": 2, "startup": 0, "acl": 0}
DIFF_CATEGORIES = tuple(STATE_CATEGORIES)

#: the captures of a record: key -> type. Every key is required; the OPTIONAL_GROUPS are required when the record says the run was performed.
CAPTURE_TYPES: Dict[str, str] = {
    "selftest": "selftest",
    "identity_signed": "identity", "identity_unsigned": "identity",
    "unsigned_before": "state", "unsigned_after_install": "state",
    "signed_before": "state", "signed_after_install": "state", "signed_after_uninstall": "state",
    "diff_unsigned_install": "diff", "diff_signed_install": "diff", "diff_signed_uninstall": "diff", "diff_compare": "compare",
    "process_capture": "procmon", "network_runtime": "network",
}
#: runs that are required only when the record says they were performed (the other must say why not)
OPTIONAL_GROUPS: Dict[str, Dict[str, str]] = {
    "standard_user_run": {"std_before": "state", "std_after_install": "state", "diff_std_install": "diff"},
    "second_run": {"second_before": "state", "second_after_install": "state", "diff_second_install": "diff", "diff_compare_second": "compare"},
}
#: the snapshots each diff is made from (before, after), and the two diffs a comparison is made from
DIFF_INPUTS = {"diff_unsigned_install": ("unsigned_before", "unsigned_after_install"), "diff_signed_install": ("signed_before", "signed_after_install"),
               "diff_signed_uninstall": ("signed_before", "signed_after_uninstall"), "diff_std_install": ("std_before", "std_after_install"),
               "diff_second_install": ("second_before", "second_after_install")}
COMPARE_INPUTS = {"diff_compare": ("diff_unsigned_install", "diff_signed_install"), "diff_compare_second": ("diff_signed_install", "diff_second_install")}
EXPECTED_SIGNER = "ReDevOps.io LLC"
#: the criteria and the capture keys each must cite (all of them), so that no criterion can rest on one placeholder file
CRITERIA_CAPTURES: Dict[str, Tuple[str, ...]] = {
    "C1": ("identity_signed",), "C2": ("identity_unsigned",),
    "C3": ("diff_unsigned_install", "diff_signed_install", "diff_compare"), "C4": ("diff_unsigned_install", "diff_signed_install", "diff_compare"),
    "C5": ("diff_signed_install",), "C6": ("diff_signed_install",), "C7": ("diff_signed_install",), "C8": ("diff_signed_install",),
    "C9": ("diff_signed_install", "process_capture"), "C10": ("process_capture",), "C11": ("process_capture", "network_runtime"),
    "C12": ("diff_signed_install", "identity_signed"), "C13": ("diff_signed_uninstall",), "C14": ("process_capture", "network_runtime"),
}
SELFTEST_CASES = (
    "a service",
    "a driver",
    "a scheduled task",
    "a Run key",
    "a firewall rule",
    "a file outside the declared locations",
    "a registry key outside the declared locations",
    "a PATH change (user)",
    "a PATH change (machine)",
    "a WMI permanent event subscription",
    "a BITS job",
    "a certificate in a root store",
    "a file association",
    "a Startup folder entry",
    "an ACL change on the install folder",
    "a new user profile",
    "a world-writable ACL on the install folder",
    "a file in ProgramData",
    "a file in System32",
    "a file in the Default profile",
    "a key in another user's hive",
    "a mimic: the product's folder under System32",
    "a mimic: the product's folder in another user's profile",
    "a mimic: the WebView2 folder under System32",
    "a mimic: the WebView2 folder in another user's profile",
    "a mimic: the Start Menu folder under ProgramData",
    "a mimic: the install folder's name in a longer folder name",
    "a mimic: the install folder's name with a suffix",
    "a mimic: the Start Menu shortcut's name in a longer name",
    "a mimic: another user's profile written in capitals",
    "a mimic: an ACL entry on another user's install folder",
    "a mimic: an ACL entry on a path that ends like the install folder",
    "a mimic: an ACL entry on a longer folder name",
    "a mimic: the vendor key's name in a longer key name",
    "a mimic: a path that climbs out of the install folder with '..'",
    "a footprint that allows a file in the drivers folder: flagged anyway",
    "a footprint that allows a file in Windows\\Tasks: flagged anyway",
    "a footprint that allows a file in the Startup folder: flagged anyway",
    "a footprint that allows a Winlogon value: flagged anyway",
    "a footprint that allows a Run value (HKLM): flagged anyway",
    "a footprint that allows a RunOnce value (HKCU): flagged anyway",
    "a footprint that allows an Image File Execution Options key: flagged anyway",
    "a footprint that allows AppInit_DLLs: flagged anyway",
    "a footprint that allows a service key: flagged anyway",
    "a footprint that allows a shell extension: flagged anyway",
    "a footprint that allows a file association key: flagged anyway",
    "a footprint that allows a service: flagged anyway",
    "a footprint that allows a driver: flagged anyway",
    "a footprint that allows a scheduled task: flagged anyway",
    "a footprint that allows a file association: flagged anyway",
    "a footprint that allows a firewall rule: flagged anyway",
    "a footprint that allows a file under \\\\?\\c:\\windows: flagged anyway",
    "a footprint that allows a file under c:/windows (forward slashes): flagged anyway",
    "a footprint that allows a file under c:\\windows. (trailing dot): flagged anyway",
    "a footprint that allows a file under 'c:\\windows ' (trailing space): flagged anyway",
    "a footprint that allows a file under c:\\winnt: flagged anyway",
    "a footprint that allows a path that climbs out of the install folder into Windows: flagged anyway",
    "a footprint that allows a shell\\open\\command value: flagged anyway",
    "a footprint that allows a shell\\runas\\command value: flagged anyway",
    "a footprint that allows a Windows Defender exclusion: flagged anyway",
    "a footprint that allows a value in HKCU\\Environment: flagged anyway",
    "a footprint that allows a Command Processor AutoRun value: flagged anyway",
    "a footprint that allows a BootExecute value: flagged anyway",
    "a footprint that allows a ShellExecuteHooks value: flagged anyway",
    "a footprint that allows a Windows NT Windows Load value: flagged anyway",
    "a footprint that allows a Windows NT Windows Run value: flagged anyway",
    "a footprint that allows BITS to be pointed at another binary: flagged anyway",
)
PROCMON_COLUMNS = ("Process Name", "PID", "Operation", "Path", "Detail")
#: command interpreters and system tools an installer must not start (the declared footprint may allow one, by name, in allowed_child_processes, by a reviewed change)
PROHIBITED_PROCESSES = ("cmd.exe", "powershell.exe", "pwsh.exe", "wscript.exe", "cscript.exe", "mshta.exe", "rundll32.exe", "regsvr32.exe", "msiexec.exe", "schtasks.exe", "sc.exe", "netsh.exe",
                        "reg.exe", "bitsadmin.exe", "certutil.exe", "wmic.exe", "net.exe", "net1.exe", "icacls.exe", "takeown.exe", "attrib.exe", "curl.exe", "bash.exe")
#: a standard user cannot read these (the standard-user run's snapshots are compared with each other, never with the elevated ones)
ADMIN_ONLY_CATEGORIES = ("firewall", "tasks", "drivers", "wmi", "bits")
LOOPBACK = re.compile(r"^(127\.\d+\.\d+\.\d+|localhost|::1|\[::1\]|0\.0\.0\.0|::)$", re.I)


class Rule:
    """A pattern for an entry's key, optionally limited to some kinds of change: 'added::regex' allows only an addition (the declared footprint's syntax). The pattern must match the WHOLE key
    (re.fullmatch, case-insensitive): a path that merely contains the product's folder name is not the product's folder. '{user}' stands for the installing user's name (the user the snapshot was
    taken as), so that the per-user patterns bind to that user's profile and to no other."""

    def __init__(self, text: str, user: str = ""):
        m = re.match(r"^((?:added|removed|changed)(?:,(?:added|removed|changed))*)::(.*)$", text)
        self.changes = set(m.group(1).split(",")) if m else {"added", "removed", "changed"}
        body = (m.group(2) if m else text).replace("{user}", re.escape(user.lower()) if user else "(?!)")
        self.pattern = re.compile(body, re.I)

    def allows(self, item: dict) -> bool:
        return item["change"] in self.changes and bool(self.pattern.fullmatch(item["key"]))


def user_of(state: dict) -> str:
    """the name of the user a snapshot was taken as ('COMPUTER\\name' -> 'name')"""
    return str(((state.get("machine") or {}).get("user") or "")).rsplit("\\", 1)[-1].strip().lower()


#: What no footprint can allow, whatever it says (enforced here, in the tool, not in the editable footprint file): whole categories (the product installs no service, driver, task, rule, certificate,
#: association, startup entry, environment change or account) and the places a persistence or privilege change goes through. Review of the footprint file is the only protection for everything else.
HARD_DENY_CATEGORIES = ("services", "drivers", "tasks", "firewall", "env", "wmi", "bits", "certs", "classes", "hives", "profiles", "startup")
HARD_DENY_PATTERNS: Dict[str, List[str]] = {
    "files": [r"[a-z]:\\(windows|winnt)(\\.*)?",                                                        # System32, SysWOW64, drivers, tasks, everything under the Windows folder
              r".*\\start menu\\programs\\startup\\.*"],
    "registry": [r".*\\currentversion\\(run|runonce|runonceex|runservices|runservicesonce)(\\.*)?", r".*\\currentversion\\policies\\explorer\\run(\\.*)?",
                 r".*\\windows nt\\currentversion\\winlogon(\\.*)?", r".*\\image file execution options(\\.*)?", r".*\\appinit_dlls",
                 r".*\\system\\(currentcontrolset|controlset\d+)\\services(\\.*)?", r".*\\shellex(\\.*)?", r".*\\classes\\clsid(\\.*)?", r".*\\classes\\\.[^\\]+(\\.*)?",
                 r".*\\active setup\\installed components(\\.*)?",
                 r".*\\shell\\(open|runas)\\command(\\.*)?", r".*\\windows defender\\exclusions(\\.*)?", r"(hkcu|hkey_current_user)\\environment(\\.*)?",
                 r".*\\session manager\\environment(\\.*)?", r".*\\command processor(\\.*)?", r".*\\session manager\\(bootexecute|setupexecute)",
                 r".*\\shellexecutehooks(\\.*)?", r".*\\windows nt\\currentversion\\windows\\(load|run)"],
}
#: what Windows does by itself and the tool allows without the footprint: the recorded StartMode of the demand-start BITS service changes by itself on some machines. Nothing else about it: a service is
#: recorded as 'PathName|StartMode|StartName', and only a CHANGE of the entry whose PathName and StartName are identical before and after, and whose StartMode is one of BITS_MODES on both sides, is noise.
BUILTIN_NOISE: Dict[str, List[str]] = {"services": ["bits"]}
BITS_MODES = ("manual", "auto", "delayed", "auto delayed", "delayed auto")
_HARD = {k: [re.compile(p, re.I) for p in v] for k, v in HARD_DENY_PATTERNS.items()}


def _service_parts(value: Any) -> Optional[Tuple[str, str, str]]:
    parts = str(value if value is not None else "").split("|")
    return (parts[0], parts[1], parts[2]) if len(parts) == 3 else None


def builtin_noise(category: str, item: dict) -> bool:
    if category != "services" or str(item.get("key", "")).lower() not in BUILTIN_NOISE["services"]:
        return False
    before, after = _service_parts(item.get("before")), _service_parts(item.get("after"))
    return bool(before and after and before[0] == after[0] and before[2] == after[2] and before[0] != "" and before[1].strip().lower() in BITS_MODES and after[1].strip().lower() in BITS_MODES)


def norm_path(key: str) -> str:
    """a Windows path as the system resolves it, for the matches that must not be fooled: forward slashes, the \\\\?\\ and \\\\.\\ prefixes, repeated separators, trailing dots and spaces of a name, '.' and '..'"""
    k = str(key).replace("/", "\\")
    for prefix in ("\\\\?\\", "\\\\.\\", "\\??\\"):
        if k.lower().startswith(prefix):
            k = k[len(prefix):]
            break
    out: List[str] = []
    for seg in k.split("\\"):
        if seg == "" and out:
            continue
        if seg == ".":
            continue
        if seg == "..":
            if len(out) > 1:
                out.pop()
            continue
        out.append(seg.rstrip(". ") if seg not in ("",) else seg)
    return "\\".join(out).lower()


def hard_denied(category: str, item: dict) -> bool:
    if category in HARD_DENY_CATEGORIES:
        return not builtin_noise(category, item)
    keys = [item["key"]] + ([norm_path(item["key"])] if category in ("files", "acl") else [])
    return any(p.fullmatch(k) for p in _HARD.get(category, []) for k in keys)


def read_capture(folder: Path, name: str) -> Tuple[Optional[Path], Optional[str]]:
    """(real path, problem). A regular file directly inside folder/captures, not a symlink, not a hard-to-trust path, not empty, not larger than MAX_CAPTURE_BYTES."""
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        return None, "its file name is not a plain file name"
    cap = Path(folder) / "captures"
    p = cap / name
    try:
        st = os.lstat(p)
    except OSError:
        return None, "the file is not there"
    import stat as _stat
    if _stat.S_ISLNK(st.st_mode):
        return None, "it is a symbolic link"
    if not _stat.S_ISREG(st.st_mode):
        return None, "it is not a regular file"
    if st.st_nlink > 1:
        return None, "it has more than one hard link"
    try:
        real = p.resolve(strict=True)
        if real.parent != (Path(folder).resolve(strict=True) / "captures"):
            return None, "its real path is outside the captures folder (a link in the path)"
    except OSError:
        return None, "its real path cannot be resolved"
    if st.st_size == 0:
        return None, "it is empty"
    if st.st_size > MAX_CAPTURE_BYTES:
        return None, f"it is larger than {MAX_CAPTURE_BYTES} bytes"
    return real, None


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _json(path: Path) -> Tuple[Optional[dict], Optional[str]]:
    try:
        d = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        return None, f"it is not JSON: {e}"
    return (d, None) if isinstance(d, dict) else (None, "it is not a JSON object")


def check_state(d: dict, standard_user: bool = False) -> Optional[str]:
    if d.get("schema") != STATE_SCHEMA:
        return f"schema is {d.get('schema')!r}, not {STATE_SCHEMA}"
    cats = d.get("categories")
    if not isinstance(cats, dict):
        return "it has no categories"
    for k, minimum in STATE_CATEGORIES.items():
        if standard_user and k in ADMIN_ONLY_CATEGORIES:
            minimum = 0
        v = cats.get(k)
        if not isinstance(v, (dict, list)):
            return f"category {k} is missing"
        if len(v) < minimum:
            return f"category {k} has {len(v)} entries, a real machine has at least {minimum}: this is a partial or empty capture"
    m = d.get("machine") or {}
    if not (m.get("os_build") and m.get("user") and m.get("taken") and isinstance(m.get("elevated"), bool)):
        return "it does not say on which machine, user, time and elevation it was taken"
    return None


def check_diff(d: dict) -> Optional[str]:
    if d.get("schema") != DIFF_SCHEMA:
        return f"schema is {d.get('schema')!r}, not {DIFF_SCHEMA}"
    if not (isinstance(d.get("categories"), dict) and set(d["categories"]) >= set(DIFF_CATEGORIES)):
        return "it does not hold every category of the state"
    if not isinstance(d.get("flagged"), list) or not isinstance(d.get("allowed"), list):
        return "it has no flagged and allowed lists"
    if not (d.get("before_sha256") and d.get("after_sha256") and d.get("tool_sha256") and d.get("declared_sha256")):
        return "it does not name the snapshots, the tool and the declared footprint it was made from"
    return None


def check_selftest(d: dict, tool_sha256: str) -> Optional[str]:
    if d.get("schema") != SELFTEST_SCHEMA:
        return f"schema is {d.get('schema')!r}, not {SELFTEST_SCHEMA}"
    if d.get("tool_sha256") != tool_sha256:
        return "it was made by another version of the diff tool than this repository's"
    cases = {c.get("name"): c for c in d.get("cases", []) if isinstance(c, dict)}
    for name in SELFTEST_CASES:
        c = cases.get(name)
        if not (c and c.get("expected") == "flag" and isinstance(c.get("flagged"), int) and c["flagged"] > 0 and c.get("ok") is True):
            return f"the self-test did not flag {name}"
    clean = cases.get("a clean install (only the declared footprint)")
    if not (clean and clean.get("expected") == "clean" and clean.get("flagged") == 0 and clean.get("ok") is True):
        return "the self-test's clean control was flagged, or is missing"
    return None if d.get("all_ok") is True else "the self-test did not pass"


def check_identity(d: dict) -> Optional[str]:
    if d.get("schema") != IDENTITY_SCHEMA:
        return f"schema is {d.get('schema')!r}, not {IDENTITY_SCHEMA}"
    if not (re.fullmatch(r"[0-9a-f]{64}", str(d.get("sha256", ""))) and isinstance(d.get("signature"), dict) and d["signature"].get("status") and d.get("name")):
        return "it has no sha256, name or signature status"
    return None


def check_compare(d: dict) -> Optional[str]:
    if d.get("schema") != COMPARE_SCHEMA:
        return f"schema is {d.get('schema')!r}, not {COMPARE_SCHEMA}"
    if d.get("equal") is not True or d.get("differences") != []:
        return "the install of the signed setup does not equal the install of the unsigned setup"
    if not (d.get("a_sha256") and d.get("b_sha256") and d.get("tool_sha256")):
        return "it does not name the two diffs and the tool"
    return None


def _remote_of(path: str) -> str:
    """the remote host of a Process Monitor network event's Path 'local:port -> remote:port'"""
    remote = path.split("->")[-1].strip() if "->" in path else ""
    return remote.rsplit(":", 1)[0].strip() if remote else ""


def check_procmon(path: Path, installer_name: str, allowed_children: Tuple[str, ...] = ()) -> Optional[str]:
    """A Process Monitor CSV export (columns Process Name, PID, Operation, Path, Detail): at least 100 events; the installer's own process among them; and, for the installer's PROCESS TREE only (the
    installer's PIDs and every process they created, followed through the Process Create events), no process of PROHIBITED_PROCESSES created (unless the declared footprint allows it by name) and no
    network operation to an address that is not loopback. Other processes of the machine (the system's, the antivirus's) are not the installer's and are not judged."""
    allowed = {a.lower() for a in allowed_children}
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            header = next(reader, [])
            if not all(c in header for c in PROCMON_COLUMNS):
                return f"it is not a Process Monitor CSV export (no columns {PROCMON_COLUMNS})"
            ni, pi, oi, ai, di = (header.index(c) for c in PROCMON_COLUMNS)
            n, seen, tree = 0, False, set()
            need = max(ni, pi, oi, ai, di)
            for row in reader:
                n += 1
                if len(row) <= need:
                    continue
                if row[ni].lower() == installer_name.lower():
                    seen = True
                    tree.add(row[pi])
                if row[pi] not in tree:
                    continue
                op = row[oi].lower()
                if op == "process create":
                    m = re.search(r"PID:\s*(\d+)", row[di])
                    if m:
                        tree.add(m.group(1))
                    image = row[ai].replace("/", "\\").rsplit("\\", 1)[-1].lower()
                    if image in PROHIBITED_PROCESSES and image not in allowed:
                        return f"the installer's process tree started {image} (event {n}): a command interpreter or system tool is never part of the declared footprint"
                elif op.startswith(("tcp ", "udp ")) and not LOOPBACK.match(_remote_of(row[ai])):
                    return f"a process of the installer's tree made a network operation to {_remote_of(row[ai])!r} (event {n}): an install makes no network connection beyond loopback"
    except (OSError, UnicodeDecodeError, csv.Error) as e:
        return f"it cannot be read as CSV: {e}"
    if n < 100:
        return f"it holds {n} events; a real install holds thousands"
    return None if seen else f"no event is of the installer's process {installer_name}"


def check_network(d: dict) -> Optional[str]:
    if d.get("schema") != NETWORK_SCHEMA:
        return f"schema is {d.get('schema')!r}, not {NETWORK_SCHEMA}"
    if not (isinstance(d.get("samples"), int) and d["samples"] >= 20 and isinstance(d.get("seconds"), (int, float)) and d["seconds"] >= 30):
        return "it sampled for less than 30 seconds or fewer than 20 times"
    if not (isinstance(d.get("processes"), list) and d["processes"] and isinstance(d.get("connections"), list) and d["connections"]):
        return "it names no product process, or no connection at all (the product listens on loopback: a capture of a product that was not running shows none)"
    if d.get("unexpected_remote") != []:
        return "a product process had a connection to a non-loopback address that the record does not declare"
    return None


def validate(kind: str, path: Path, installer_name: str, tool_sha256: str, allowed_children: Tuple[str, ...] = (), standard_user: bool = False) -> Optional[str]:
    """None when the capture of this type is acceptable, else why not."""
    if kind == "procmon":
        return check_procmon(path, installer_name, allowed_children)
    if kind == "state":
        d, why = _json(path)
        return why or check_state(d, standard_user)
    d, why = _json(path)
    if why:
        return why
    if kind == "selftest":
        return check_selftest(d, tool_sha256)
    checks = {"state": check_state, "diff": check_diff, "compare": check_compare, "identity": check_identity, "network": check_network}
    return checks[kind](d) if kind in checks else f"unknown capture type {kind}"


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def check_record(rec: dict, folder: Path, installer_name: str, tool_sha256: str, declared_sha256: str, declared: Optional[dict] = None, tools: Optional[tuple] = None) -> Dict[str, List[str]]:
    """Everything about the captures of one record, as problems by group (empty lists = fine):
    files     each capture is a regular file (not a link) of the right size, with the sha256 the record names, of the type its key stands for and parsing as it
    bindings  the captures are about each other as they must be: the identities are of the two setups, each diff is of the snapshots it names, no diff flags anything, the comparisons are equal,
              the self-test and every diff were made by this repository's tool and footprint, every snapshot was taken on one machine
    criteria  every criterion cites the captures of the types it needs
    context   the user context (elevation, per-user/per-machine, prompts), the second run, the standard-user run and the stated limits of the method"""
    out: Dict[str, List[str]] = {"files": [], "bindings": [], "criteria": [], "context": []}
    declared = declared or {}
    allowed_children = tuple(str(x) for x in (declared.get("allowed_child_processes") or []))
    caps = rec.get("captures") if isinstance(rec.get("captures"), dict) else {}
    ctx = rec.get("context") if isinstance(rec.get("context"), dict) else {}
    wanted = dict(CAPTURE_TYPES)
    for group, members in OPTIONAL_GROUPS.items():
        if isinstance(ctx.get(group), dict) and ctx[group].get("performed") is True:
            wanted.update(members)
    loaded: Dict[str, dict] = {}
    paths: Dict[str, Path] = {}
    sums: Dict[str, str] = {}
    for key, kind in wanted.items():
        entry = caps.get(key)
        if not isinstance(entry, dict):
            out["files"].append(f"{key}: the record names no such capture")
            continue
        name = entry.get("file")
        real, why = read_capture(folder, str(name or ""))
        if why or real is None:
            out["files"].append(f"{key}: {name!r}: {why}")
            continue
        digest = sha256_file(real)
        if entry.get("sha256") != digest:
            out["files"].append(f"{key}: the file is not the one the record names (sha256 differs)")
            continue
        problem = validate(kind, real, installer_name, tool_sha256, allowed_children, standard_user=key.startswith("std_"))
        if problem:
            out["files"].append(f"{key} ({kind}): {problem}")
            continue
        paths[key], sums[key] = real, digest
        if kind not in ("procmon",):
            loaded[key] = json.loads(real.read_text(encoding="utf-8-sig"))
    extra = sorted(set(caps) - set(wanted))
    if extra:
        out["files"].append("captures the record has no use for: " + ", ".join(extra))
    # no two keys may be one file (one placeholder cannot stand for several captures)
    seen: Dict[str, str] = {}
    for key, digest in sums.items():
        if digest in seen:
            out["files"].append(f"{key} and {seen[digest]} are the same file")
        seen.setdefault(digest, key)

    inst = rec.get("installer") if isinstance(rec.get("installer"), dict) else {}
    ident_s, ident_u = loaded.get("identity_signed"), loaded.get("identity_unsigned")
    if ident_s is not None:
        sig = ident_s.get("signature") or {}
        if ident_s.get("name") != inst.get("name"):
            out["bindings"].append("identity_signed names another file than the installer the record names")
        if ident_s.get("sha256") != inst.get("sha256"):
            out["bindings"].append("identity_signed is of another file than the signed setup the record names")
        if sig.get("status") != "Valid" or EXPECTED_SIGNER not in str(sig.get("signer", "")) or sig.get("timestamped") is not True:
            out["bindings"].append(f"identity_signed: the Authenticode signature is not Valid, by {EXPECTED_SIGNER}, with a timestamp")
    if ident_u is not None:
        if ident_u.get("sha256") != inst.get("unsigned_sha256"):
            out["bindings"].append("identity_unsigned is of another file than the frozen unsigned setup the record names")
        if (ident_u.get("signature") or {}).get("status") == "Valid":
            out["bindings"].append("identity_unsigned carries a valid signature: it is not the unsigned setup")
    if "selftest" in loaded and loaded["selftest"].get("declared_sha256") != declared_sha256:
        out["bindings"].append("selftest was made with another declared footprint than this repository's")
    for key, (b, a) in DIFF_INPUTS.items():
        if key not in loaded:
            continue
        d = loaded[key]
        if b not in sums or a not in sums or d.get("before_sha256") != sums[b] or d.get("after_sha256") != sums[a]:
            out["bindings"].append(f"{key} was not made from the snapshots {b} and {a} of this record")
        if d.get("tool_sha256") != tool_sha256 or d.get("declared_sha256") != declared_sha256:
            out["bindings"].append(f"{key} was made by another diff tool or another declared footprint than this repository's")
        if d.get("flagged") != []:
            out["bindings"].append(f"{key} flags {len(d.get('flagged') or [])} differences the declared footprint does not allow")
    states = {k: v for k, v in loaded.items() if v.get("schema") == STATE_SCHEMA}
    user = user_of(next(iter(states.values()), {})) if states else ""
    leftovers = {k: [Rule(p, user) for p in v] for k, v in (declared.get("allowed_leftovers") or {}).items()}
    if "diff_signed_uninstall" in loaded:
        for it in loaded["diff_signed_uninstall"].get("allowed") or []:
            if isinstance(it, dict) and not it.get("noise") and not any(r.allows(it) for r in leftovers.get(it.get("category", ""), [])):
                out["bindings"].append(f"the uninstall left {it.get('category')} {it.get('key')} ({it.get('change')}): it is not a declared leftover")
                break
    for key, (x, y) in COMPARE_INPUTS.items():
        if key not in loaded:
            continue
        d = loaded[key]
        if x not in sums or y not in sums or d.get("a_sha256") != sums[x] or d.get("b_sha256") != sums[y]:
            out["bindings"].append(f"{key} was not made from {x} and {y} of this record")
        if d.get("tool_sha256") != tool_sha256 or d.get("declared_sha256") != declared_sha256:
            out["bindings"].append(f"{key} was made by another diff tool or another declared footprint than this repository's")
    states = {k: v for k, v in loaded.items() if v.get("schema") == STATE_SCHEMA}
    machines = {(v["machine"]["os_build"], v["machine"].get("computer", ""), user_of(v)) for k, v in states.items() if not k.startswith(("std_", "second_"))}
    if len(machines) > 1:
        out["bindings"].append("the snapshots of the main run were not all taken on one machine, OS build and user")
    for k in ("unsigned_before", "unsigned_after_install", "signed_before", "signed_after_install", "signed_after_uninstall"):
        if k in states and states[k]["machine"].get("elevated") is not ctx.get("elevated"):
            out["bindings"].append(f"{k} was taken {'elevated' if states[k]['machine'].get('elevated') else 'not elevated'}, the record says {ctx.get('elevated')}")
    # the gate does not trust a diff, a comparison or a self-test for what it says about itself: it makes them again from the hash-bound snapshots and this repository's footprint and tool
    if tools is None:
        out["bindings"].append("the diff tool and the footprint of this repository were not given to the check: nothing can be recomputed, so nothing is accepted")
    else:
        dm, dpath = tools

        def same(a: Any, b: Any) -> bool:
            return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
        for key, (b, a) in DIFF_INPUTS.items():
            if key in loaded and b in paths and a in paths and not same(json.loads(json.dumps(dm.make_diff(paths[b], paths[a], dpath))), loaded[key]):
                out["bindings"].append(f"{key} is not what this repository's diff tool makes of the snapshots it names (it was edited, or made by another tool or footprint)")
        for key, (x, y) in COMPARE_INPUTS.items():
            if key in loaded and x in paths and y in paths and not same(json.loads(json.dumps(dm.compare(paths[x], paths[y], dpath))), loaded[key]):
                out["bindings"].append(f"{key} is not what this repository's diff tool makes of the two diffs it names (it was edited, or made by another tool or footprint)")
        if "selftest" in loaded and not same(json.loads(json.dumps(dm.selftest_result(dpath))), loaded["selftest"]):
            out["bindings"].append("selftest is not what this repository's diff tool produces (it was edited, or made by another tool or footprint)")
    # criteria cite the captures they need
    crit = rec.get("criteria") if isinstance(rec.get("criteria"), dict) else {}
    for c, need in CRITERIA_CAPTURES.items():
        ev = (crit.get(c) or {}).get("evidence") if isinstance(crit.get(c), dict) else None
        if not isinstance(ev, list) or not set(need) <= set(ev) or not set(ev) <= set(caps):
            out["criteria"].append(f"{c} must cite {', '.join(need)} (it cites {ev})")
    # context
    out["context"] += context_problems(rec, ctx, states, loaded)
    return out


def context_problems(rec: dict, ctx: dict, states: Dict[str, dict], loaded: Dict[str, dict]) -> List[str]:
    p: List[str] = []
    if ctx.get("elevated") is not True:
        p.append("the main run is the elevated one (administrator): context.elevated must be true")
    if ctx.get("install_scope") != "per-user":
        p.append("context.install_scope must be 'per-user' (the setup installs under the user's profile: a per-machine install is another product shape and is refused until this document says so)")
    if ctx.get("prompt") not in ("none", "uac", "other") or (ctx.get("prompt") != "none" and not str(ctx.get("prompt_detail", "")).strip()):
        p.append("context.prompt must say 'none', 'uac' or 'other', and what the prompt said unless it is 'none'")
    std = ctx.get("standard_user_run") if isinstance(ctx.get("standard_user_run"), dict) else {}
    if std.get("performed") is True:
        if std.get("prompt") not in ("none", "uac", "other") or (std.get("prompt") != "none" and not str(std.get("prompt_detail", "")).strip()):
            p.append("context.standard_user_run.prompt must say 'none', 'uac' or 'other', and what it said unless it is 'none'")
        for k in ("std_before", "std_after_install"):
            if k in states and states[k]["machine"].get("elevated") is not False:
                p.append(f"{k} was taken elevated: the standard-user run is not elevated")
        d = loaded.get("diff_std_install")
        if d is not None and d.get("flagged") != []:
            p.append("the standard-user install flags differences")
    elif not (std.get("performed") is False and len(str(std.get("reason_not_performed", "")).strip()) >= 20):
        p.append("context.standard_user_run must be performed, or say in at least 20 characters why the setup cannot be run by a standard user")
    sec = ctx.get("second_run") if isinstance(ctx.get("second_run"), dict) else {}
    if sec.get("performed") is True:
        a, b = states.get("signed_before"), states.get("second_before")
        if a and b and (a["machine"].get("user") == b["machine"].get("user") or str(a["machine"].get("taken", ""))[:10] == str(b["machine"].get("taken", ""))[:10]):
            p.append("the second run was not under a different user name and on a different date than the first")
        d = loaded.get("diff_compare_second")
        if d is not None and d.get("equal") is not True:
            p.append("the second install is not equal to the first")
    elif not (sec.get("performed") is False and len(str(sec.get("reason_not_performed", "")).strip()) >= 20):
        p.append("context.second_run (a second install under another user name and on another date) must be performed, or say in at least 20 characters why not")
    lim = rec.get("limitations") if isinstance(rec.get("limitations"), dict) else {}
    if lim.get("condition_dependent_script_acknowledged") is not True:
        p.append("limitations.condition_dependent_script_acknowledged must be true: an installer script can branch on user name, date, machine or locale, and one run does not see the other branches")
    hdr = lim.get("static_header_check") if isinstance(lim.get("static_header_check"), dict) else {}
    if not (hdr.get("performed") is False and len(str(hdr.get("reason", "")).strip()) >= 20):
        p.append("limitations.static_header_check must say plainly that it was not performed and why (the compiled installer script cannot be extracted by the 7-Zip build in use)")
    return p
