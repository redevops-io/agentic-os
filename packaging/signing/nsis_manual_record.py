#!/usr/bin/env python3
"""The person's helper for the manual verification of the NSIS setup (NSIS-MANUAL-VERIFICATION.md). Standard library only; it writes no verdict: the person decides, the gate judges.

    nsis_manual_record.py template --out DIR --commit SHA --tree SHA --signed-sha256 H --unsigned-sha256 H --post-sign-record FILE --installer-name NAME
        writes DIR/person.json with every step and criterion present and set to "pending", and DIR/captures/ ; the person fills it in
    nsis_manual_record.py seal --record DIR/person.json
        recomputes the sha256 of every capture file named in the record from DIR/captures/ (a missing or empty file is an error); run it after the last edit and before signing
    nsis_manual_record.py check --record DIR/person.json --signed-sha256 H --unsigned-sha256 H --commit SHA [--post-sign-record FILE] [--allowed-signers FILE]
        runs the gate's own checks (gate_retention.nsis_manual_rows) and prints what fails; exit 0 only when nothing does
Then the person signs the sealed record:  ssh-keygen -Y sign -n redevops-nsis-manual@v1 -f <their key> DIR/person.json   (writes DIR/person.json.sig)."""
import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional

HERE = Path(__file__).resolve().parent


def gate_module():
    spec = importlib.util.spec_from_file_location("gate_retention", HERE.parent / "acceptance" / "gate_retention.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("gate_retention", m)
    spec.loader.exec_module(m)
    return m


def template(a: argparse.Namespace) -> dict:
    gr = gate_module()
    out = Path(a.out)
    (out / "captures").mkdir(parents=True, exist_ok=True)
    rec = {"schema": gr.NSIS_SCHEMA, "result": "pending", "date": "", "candidate": {"commit": a.commit, "tree": a.tree},
           "installer": {"name": a.installer_name, "sha256": a.signed_sha256, "unsigned_sha256": a.unsigned_sha256},
           "post_sign_record_sha256": hashlib.sha256(Path(a.post_sign_record).read_bytes()).hexdigest(),
           "performer": {"principal": "", "name": "", "organisation": "", "person": True, "not_build_author": False, "not_signer": False, "independence_statement": "",
                         "machine": {"os_build": "", "virtual": True, "snapshot_reverted": False}},
           "steps": {s: {"result": "pending", "finished": ""} for s in gr.NSIS_STEPS},
           "criteria": {c: {"result": "pending", "detail": "", "evidence": []} for c in gr.NSIS_CRITERIA},
           "differences_from_unsigned": [], "captures": {k: {"file": "", "sha256": ""} for k in gr.NSIS_CAPTURES}}
    (out / "person.json").write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return rec


def seal(record: Path) -> dict:
    rec = json.loads(Path(record).read_text(encoding="utf-8"))
    caps = rec.get("captures") or {}
    for key, entry in caps.items():
        f = Path(record).parent / "captures" / str(entry.get("file", ""))
        if not entry.get("file") or "/" in entry["file"] or "\\" in entry["file"] or not f.is_file() or f.stat().st_size == 0:
            raise SystemExit(f"capture {key}: {entry.get('file')!r} is not a non-empty file in {Path(record).parent / 'captures'}")
        entry["sha256"] = hashlib.sha256(f.read_bytes()).hexdigest()
    Path(record).write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return rec


def problems(record: Path, gate_extra: Dict[str, object]) -> List[str]:
    gr = gate_module()
    doc = json.loads(Path(record).read_text(encoding="utf-8"))
    gate = {"_path": str(record), "allowed_signers": "packaging/signing/nsis-verifiers.allowed-signers", **gate_extra}
    return [name for name, status in gr.nsis_manual_rows(doc, gate) if status != "pass"]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("template")
    for n in ("out", "commit", "tree", "signed-sha256", "unsigned-sha256", "post-sign-record", "installer-name"):
        t.add_argument("--" + n, required=True)
    s = sub.add_parser("seal")
    s.add_argument("--record", required=True)
    c = sub.add_parser("check")
    for n in ("record", "signed-sha256", "unsigned-sha256", "commit"):
        c.add_argument("--" + n, required=True)
    c.add_argument("--post-sign-record")
    c.add_argument("--allowed-signers")
    a = ap.parse_args(argv)
    if a.cmd == "template":
        template(a)
        print(f"template written: {a.out}/person.json (fill it in, put the captures in {a.out}/captures/, seal, sign)")
        return 0
    if a.cmd == "seal":
        seal(Path(a.record))
        print("every capture hash recomputed; now sign the record")
        return 0
    extra = {"_signed": {"windows-x64 (nsis exe)": a.signed_sha256}, "_artifacts": {"windows-x64 (nsis exe)": a.unsigned_sha256}, "_candidate_commit": a.commit}
    if a.post_sign_record:
        extra["_post_sign_record_sha256"] = hashlib.sha256(Path(a.post_sign_record).read_bytes()).hexdigest()
    if a.allowed_signers:
        extra["allowed_signers"] = a.allowed_signers
    bad = problems(Path(a.record), extra)
    for b in bad:
        print("NSIS MANUAL RECORD: " + b, file=sys.stderr)
    print("the record satisfies the gate" if not bad else "")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
