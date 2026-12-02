"""A valid manual verification of the NSIS setup, signed with a throwaway key, for the tests of the gate (packaging/signing/NSIS-MANUAL-VERIFICATION.md)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from pathlib import Path

NAMESPACE = "redevops-nsis-manual@v1"
PRINCIPAL = "verifier@example.invalid"
STEPS = [f"S{i}" for i in range(1, 8)]
CRITERIA = [f"C{i}" for i in range(1, 15)]
CAPTURES = ("baseline_unsigned_capture", "observed_signed_capture", "system_diff_unsigned", "system_diff_signed", "system_diff_uninstall")
COMMIT = "c" * 40


def make_keys(folder: Path | None = None) -> dict:
    folder = Path(folder or tempfile.mkdtemp(prefix="nsis-keys-"))
    folder.mkdir(parents=True, exist_ok=True)
    key = folder / "verifier_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", PRINCIPAL, "-f", str(key)], check=True, capture_output=True)
    pub = key.with_suffix(".pub").read_text().strip()
    allowed = folder / "nsis-verifiers.allowed-signers"
    allowed.write_text(f'{PRINCIPAL} namespaces="{NAMESPACE}" {pub}\n')
    return {"key": key, "allowed": allowed, "folder": folder}


def record(signed: str, unsigned: str, post_sign: str = "a" * 64, commit: str = COMMIT) -> dict:
    caps = {k: {"file": f"{k}.txt", "sha256": ""} for k in CAPTURES}
    return {"schema": "redevops.nsis-manual-verification/1", "result": "pass", "date": "2026-12-03", "candidate": {"commit": commit, "tree": "d" * 40},
            "installer": {"name": "Agentic Apps R0-prime_0.1.9_x64-setup.exe", "sha256": signed, "unsigned_sha256": unsigned}, "post_sign_record_sha256": post_sign,
            "performer": {"principal": PRINCIPAL, "name": "A Person", "organisation": "An independent organisation", "person": True, "not_build_author": True, "not_signer": True,
                          "independence_statement": "I did not write, build, test or sign this candidate.",
                          "machine": {"os_build": "Windows 11 26100.1", "virtual": True, "snapshot_reverted": True}},
            "steps": {s: {"result": "pass", "finished": "2026-12-03T10:00:00Z"} for s in STEPS},
            "criteria": {c: {"result": "pass", "detail": f"{c} checked in the captures", "evidence": ["system_diff_signed"]} for c in CRITERIA},
            "differences_from_unsigned": [], "captures": caps}


def write_manual(folder: Path, keys: dict, signed: str, unsigned: str, *, post_sign: str = "a" * 64, commit: str = COMMIT, mutate=None, sign: bool = True) -> Path:
    """The gate's manual folder: person.json, its signature, captures/*.txt, tested.json."""
    folder.mkdir(parents=True, exist_ok=True)
    cap = folder / "captures"
    cap.mkdir(exist_ok=True)
    rec = record(signed, unsigned, post_sign, commit)
    for k, entry in rec["captures"].items():
        data = f"capture {k}\n".encode()
        (cap / entry["file"]).write_bytes(data)
        entry["sha256"] = hashlib.sha256(data).hexdigest()
    if mutate:
        mutate(rec, cap)
    path = folder / "person.json"
    path.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")
    sig = path.with_name("person.json.sig")
    sig.unlink(missing_ok=True)
    if sign:
        subprocess.run(["ssh-keygen", "-Y", "sign", "-n", NAMESPACE, "-f", str(keys["key"]), str(path)], check=True, capture_output=True)
    (folder / "tested.json").write_text(json.dumps({"artifact": "the signed NSIS setup", "sha256": "0" * 64, "installer_sha256": signed}))
    return path
