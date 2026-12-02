"""A valid manual verification of the NSIS setup, signed with throwaway keys, for the tests of the gate (packaging/signing/NSIS-MANUAL-VERIFICATION.md).

The captures are real in shape: state snapshots as large as the gate demands, diffs and comparisons made by packaging/signing/nsis_state_diff.py itself, the self-test it writes, a Process Monitor
CSV and a network capture. They are synthetic in content (no Windows here); the gate is tested on what it can check, not on what a person saw."""
from __future__ import annotations

import copy
import csv
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SIGNING = Path(__file__).resolve().parents[1] / "packaging" / "signing"
sys.path.insert(0, str(SIGNING))
import nsis_captures as caps  # noqa: E402
import nsis_state_diff as sd  # noqa: E402

NAMESPACE = "redevops-nsis-manual@v1"
REGISTER_NAMESPACE = "redevops-nsis-verifiers@v1"
EXCEPTIONS_NAMESPACE = "redevops-gate-exceptions@v1"
PRESIGN_NAMESPACE = "redevops-presign@v1"
REPORT_NAMESPACE = "redevops-release-gate@v1"
PRINCIPAL = "verifier@example.invalid"
STEPS = [f"S{i}" for i in range(1, 8)]
CRITERIA = [f"C{i}" for i in range(1, 15)]
CAPTURES = tuple(caps.CAPTURE_TYPES)
COMMIT = "c" * 40
INSTALLER = "Agentic Apps R0-prime_0.1.9_x64-setup.exe"
USER = "tester"
DECLARED = SIGNING / "nsis-declared-footprint.json"


def fingerprint(pub: Path) -> str:
    return subprocess.run(["ssh-keygen", "-lf", str(pub)], capture_output=True, text=True, check=True).stdout.split()[1]


def sign_file(path: Path, key: Path, namespace: str) -> Path:
    sig = path.with_name(path.name + ".sig")
    sig.unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-Y", "sign", "-n", namespace, "-f", str(key), str(path)], check=True, capture_output=True)
    return sig


def make_keys(folder: Path | None = None) -> dict:
    """The verifier's key and allowed-signers list, a throwaway RELEASE key (the owner's), and the owner-signed register that lists the verifier."""
    folder = Path(folder or tempfile.mkdtemp(prefix="nsis-keys-"))
    folder.mkdir(parents=True, exist_ok=True)
    key = folder / "verifier_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", PRINCIPAL, "-f", str(key)], check=True, capture_output=True)
    pub = key.with_suffix(".pub").read_text().strip()
    allowed = folder / "nsis-verifiers.allowed-signers"
    allowed.write_text(f'{PRINCIPAL} namespaces="{NAMESPACE}" {pub}\n')
    rkey = folder / "release_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "owner", "-f", str(rkey)], check=True, capture_output=True)
    rpub = rkey.with_suffix(".pub")
    register = folder / "nsis-verifiers.register.json"
    write_register(register, rkey, [{"principal": PRINCIPAL, "name": "A Person", "organisation": "An independent organisation", "handle": "a-person",
                                     "key_fingerprint": fingerprint(key.with_suffix(".pub")), "chosen_by_owner": "chosen by the owner on 2026-12-01 after a conversation; not an agent, to the owner's knowledge"}])
    return {"key": key, "allowed": allowed, "folder": folder, "release_key": rkey, "release_pub": rpub, "release_fp": fingerprint(rpub), "register": register}


def write_register(path: Path, release_key: Path, verifiers: list) -> None:
    path.write_text(json.dumps({"schema": "redevops.nsis-verifiers/1", "verifiers": verifiers}, indent=1, sort_keys=True) + "\n")
    sign_file(path, release_key, REGISTER_NAMESPACE)


# ── synthetic captures ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def base_state(user: str = USER, taken: str = "2026-12-03T09:00:00Z", elevated: bool = True, build: str = "10.0.26100.1", computer: str = "WIN-TEST") -> dict:
    cats = {
        "files": {f"c:\\windows\\system32\\f{i}.dll": f"{i}|" for i in range(260)},
        "registry": {f"hklm\\software\\vendor\\k{i}\\v": str(i) for i in range(130)},
        "services": {f"svc{i}": "c:\\windows\\x.exe|auto|localsystem" for i in range(14)},
        "drivers": {f"drv{i}": "c:\\windows\\system32\\drivers\\x.sys|boot" for i in range(14)},
        "tasks": {f"\\Microsoft\\Windows\\t{i}": "x.exe" for i in range(8)},
        "firewall": {f"rule{i}": "True|Inbound|Allow|rule" for i in range(14)},
        "env": {"user:PATH": "c:\\users\\" + user + "\\bin", "machine:PATH": "c:\\windows\\system32", "user:TEMP": "x", "machine:TEMP": "y", "machine:OS": "Windows_NT", "machine:windir": "c:\\windows"},
        "wmi": {}, "bits": {},
        "certs": {f"LocalMachine\\Root\\{i:040x}": f"CN=Root {i}" for i in range(14)},
        "classes": {f".ext{i}": f"ext{i}file" for i in range(28)},
        "hives": {"HKEY_USERS\\S-1-5-18": "", "HKEY_USERS\\S-1-5-21-1-1-1-1001": ""},
        "profiles": {f"c:\\users\\{n}": "" for n in ("default", "public", user)},
        "startup": {}, "acl": {},
    }
    return {"schema": caps.STATE_SCHEMA, "machine": {"os_build": build, "user": f"{computer}\\{user}", "computer": computer, "elevated": elevated, "taken": taken, "locale": "en-US"}, "categories": cats}


def installed(state: dict, user: str = USER, payload: str = "unsigned") -> dict:
    s = copy.deepcopy(state)
    d = f"c:\\users\\{user}\\appdata\\local\\agentic apps r0-prime"
    c = s["categories"]
    for name, size in (("agentic-r0prime.exe", 9000), ("redevops-sidecar.exe", 7000), ("uninstall.exe", 400)):       # the signed payloads: a signature changes their size and hash and nothing else
        c["files"][f"{d}\\{name}"] = f"{size + (50 if payload == 'signed' else 0)}|{('b' if payload == 'signed' else 'a') * 10}"
    c["files"][f"{d}\\resources.pak"] = "120|" + "c" * 10
    c["files"][f"c:\\users\\{user}\\appdata\\roaming\\microsoft\\windows\\start menu\\programs\\agentic apps r0-prime\\agentic apps r0-prime.lnk"] = "900|"
    c["registry"]["HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\"] = ""
    c["registry"]["HKEY_CURRENT_USER\\Software\\ReDevOps.io LLC\\Agentic Apps R0-prime\\installdir"] = d
    c["registry"]["HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Agentic Apps R0-prime\\UninstallString"] = f"{d}\\uninstall.exe"
    c["acl"][d] = "O:BAG:DUD:(A;;FA;;;SY)"
    return s


def write_json(path: Path, doc: dict) -> None:
    path.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def procmon_csv(path: Path, installer: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Time of Day", "Process Name", "PID", "Operation", "Path", "Result", "Detail"])
        for i in range(400):
            w.writerow(["9:00:00.%04d AM" % i, installer if i % 2 else "agentic-r0prime.exe", 1000 + i % 7, "WriteFile", f"C:\\Users\\{USER}\\AppData\\Local\\Agentic Apps R0-prime\\f{i}", "SUCCESS", ""])


def identity(installer: str, sha: str, signed: bool) -> dict:
    sig = {"status": "Valid", "signer": "CN=ReDevOps.io LLC, O=ReDevOps.io LLC", "issuer": "CN=Microsoft ID Verified CS", "timestamped": True, "timestamper": "CN=Microsoft Timestamp"} if signed \
        else {"status": "NotSigned", "signer": "", "issuer": "", "timestamped": False, "timestamper": ""}
    return {"schema": caps.IDENTITY_SCHEMA, "name": installer, "sha256": sha, "size": 123456, "signature": sig, "taken": "2026-12-03T09:00:00Z"}


def network() -> dict:
    return {"schema": caps.NETWORK_SCHEMA, "seconds": 60, "samples": 60, "processes": ["agentic-r0prime", "redevops-sidecar"], "taken": "2026-12-03T09:30:00Z", "unexpected_remote": [],
            "connections": [{"process": "agentic-r0prime", "proto": "tcp", "local": "127.0.0.1:41000", "remote": "127.0.0.1", "remote_port": "41001", "state": "Established"}]}


def make_captures(cap: Path, signed: str, unsigned: str, *, performed: tuple = ()) -> dict:
    """Write every capture the record needs into cap (the diff tool makes the diffs, the comparison and the self-test) and return {key: file name}."""
    cap.mkdir(parents=True, exist_ok=True)
    files = {}

    def put(key: str, doc: dict) -> None:
        name = f"{key}.json"
        write_json(cap / name, doc)
        files[key] = name
    def at(n: int, **kw) -> dict:                  # every snapshot is taken at its own time: two snapshots that are one file are one placeholder
        return base_state(taken=f"2026-12-03T09:{n:02d}:00Z", **kw)
    put("unsigned_before", at(1))
    put("unsigned_after_install", installed(at(2), payload="unsigned"))
    put("signed_before", at(3))
    put("signed_after_install", installed(at(4), payload="signed"))
    put("signed_after_uninstall", at(5))
    for key, (b, a) in caps.DIFF_INPUTS.items():
        if b in files and a in files:
            write_json(cap / f"{key}.json", sd.make_diff(cap / files[b], cap / files[a], DECLARED))
            files[key] = f"{key}.json"
    write_json(cap / "diff_compare.json", sd.compare(cap / "diff_unsigned_install.json", cap / "diff_signed_install.json", DECLARED))
    files["diff_compare"] = "diff_compare.json"
    sd.selftest(DECLARED, cap / "selftest.json")
    files["selftest"] = "selftest.json"
    put("identity_signed", identity(INSTALLER, signed, True))
    put("identity_unsigned", identity(INSTALLER, unsigned, False))
    procmon_csv(cap / "process_capture.csv", INSTALLER)
    files["process_capture"] = "process_capture.csv"
    put("network_runtime", network())
    if "standard_user_run" in performed:
        put("std_before", at(6, user="std", elevated=False))
        put("std_after_install", installed(at(7, user="std", elevated=False), user="std", payload="signed"))
        write_json(cap / "diff_std_install.json", sd.make_diff(cap / files["std_before"], cap / files["std_after_install"], DECLARED))
        files["diff_std_install"] = "diff_std_install.json"
    if "second_run" in performed:
        put("second_before", base_state(user="other", taken="2026-12-09T09:00:00Z"))
        put("second_after_install", installed(base_state(user="other", taken="2026-12-09T09:01:00Z"), user="other", payload="signed"))
        write_json(cap / "diff_second_install.json", sd.make_diff(cap / files["second_before"], cap / files["second_after_install"], DECLARED))
        files["diff_second_install"] = "diff_second_install.json"
        write_json(cap / "diff_compare_second.json", sd.compare(cap / "diff_signed_install.json", cap / "diff_second_install.json", DECLARED))
        files["diff_compare_second"] = "diff_compare_second.json"
    return files


def record(signed: str, unsigned: str, post_sign: str = "a" * 64, commit: str = COMMIT, performed: tuple = ()) -> dict:
    ctx = {"elevated": True, "install_scope": "per-user", "prompt": "none", "prompt_detail": "",
           "standard_user_run": {"performed": True, "prompt": "none", "prompt_detail": ""} if "standard_user_run" in performed
           else {"performed": False, "reason_not_performed": "not performed in this fixture: the test says so in plain words"},
           "second_run": {"performed": True} if "second_run" in performed else {"performed": False, "reason_not_performed": "no second virtual machine was available for this fixture"}}
    return {"schema": "redevops.nsis-manual-verification/1", "result": "pass", "date": "2026-12-03", "candidate": {"commit": commit, "tree": "d" * 40},
            "installer": {"name": INSTALLER, "sha256": signed, "unsigned_sha256": unsigned}, "post_sign_record_sha256": post_sign,
            "performer": {"principal": PRINCIPAL, "name": "A Person", "organisation": "An independent organisation", "person": True, "not_build_author": True, "not_signer": True,
                          "independence_statement": "I did not write, build, test or sign this candidate.",
                          "machine": {"os_build": "Windows 11 26100.1", "virtual": True, "snapshot_reverted": True}},
            "steps": {s: {"result": "pass", "finished": "2026-12-03T10:00:00Z"} for s in STEPS},
            "context": ctx,
            "limitations": {"condition_dependent_script_acknowledged": True,
                            "static_header_check": {"performed": False, "reason": "the compiled installer script cannot be extracted by the 7-Zip build the comparison uses"}},
            "criteria": {c: {"result": "pass", "detail": f"{c} checked in the captures", "evidence": list(caps.CRITERIA_CAPTURES[c])} for c in CRITERIA},
            "differences_from_unsigned": [], "captures": {}}


def write_manual(folder: Path, keys: dict, signed: str, unsigned: str, *, post_sign: str = "a" * 64, commit: str = COMMIT, mutate=None, sign: bool = True, performed: tuple = ()) -> Path:
    """The gate's manual folder: person.json, its signature, captures/, tested.json."""
    folder.mkdir(parents=True, exist_ok=True)
    cap = folder / "captures"
    for old in cap.glob("*") if cap.is_dir() else []:
        if old.is_dir() and not old.is_symlink():
            shutil.rmtree(old)
        else:
            old.unlink()
    rec = record(signed, unsigned, post_sign, commit, performed)
    files = make_captures(cap, signed, unsigned, performed=performed)
    for k, name in files.items():
        rec["captures"][k] = {"file": name, "sha256": hashlib.sha256((cap / name).read_bytes()).hexdigest()}
    if mutate:
        mutate(rec, cap)
    path = folder / "person.json"
    path.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")
    sig = path.with_name("person.json.sig")
    sig.unlink(missing_ok=True)
    if sign:
        sign_file(path, keys["key"], NAMESPACE)
    (folder / "tested.json").write_text(json.dumps({"artifact": "the signed NSIS setup", "sha256": "0" * 64, "installer_sha256": signed}))
    return path


def reseal(rec: dict, cap: Path, key: str, doc: dict | None = None) -> None:
    """After a test changed a capture file: rewrite the record's hash for it, so that the refusal is for the capture's content and not for a stale hash."""
    if doc is not None:
        write_json(cap / rec["captures"][key]["file"], doc)
    rec["captures"][key]["sha256"] = hashlib.sha256((cap / rec["captures"][key]["file"]).read_bytes()).hexdigest()


def load_capture(cap: Path, rec: dict, key: str) -> dict:
    return json.loads((cap / rec["captures"][key]["file"]).read_text(encoding="utf-8-sig"))


def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)
