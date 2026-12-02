#!/usr/bin/env python3
"""Compare what a final signed Windows installer contains with what the qualified unsigned installer contained. Standard library only.

    windows_payload_compare.py compare --unsigned DIR --signed DIR --manifest M [--out result.json]

DIR is the extracted content of an installer (msiexec /a or msiextract for the MSI; 7zz for the NSIS setup). The comparison is exhaustive and fails on anything it cannot
account for:
  * the two sets of relative paths must be equal in both directions (a missing file and an unexpected file both fail);
  * every file that is not a signable payload must be byte-identical;
  * a signable payload (a file whose sha256 in the unsigned extract is one the prebuild manifest names) must in the signed extract have a signature, the same PE Authenticode
    digest as the manifest says, and a different sha256 (an unsigned file in the signed installer fails); this is the ONLY executable change allowed, and the only
    differences it may have are the ones the digest ignores: the signature, the checksum field and the certificate-table entry.
The container itself (the .msi or the setup .exe) is a different file by construction and is not compared here: its signature is verified separately and its hash is linked to
the unsigned one in signing-link.json. The NSIS uninstaller is written at install time (7-Zip may also list its image inside the setup); it is checked after an install, by check-uninstaller."""
import argparse
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import windows_prebuild_manifest as wpm  # noqa: E402


def files_of(root: str) -> Dict[str, str]:
    out = {}
    for dirpath, _, names in os.walk(root):
        for n in names:
            p = os.path.join(dirpath, n)
            out[os.path.relpath(p, root).replace(os.sep, "/")] = p
    return out


def compare(unsigned: str, signed: str, manifest: dict, installed_uninstaller: Optional[str] = None, signed_hashes: Optional[Dict[str, str]] = None) -> dict:
    a, b = files_of(unsigned), files_of(signed)
    by_hash = {p["sha256"]: p for p in manifest["payloads"]}
    by_digest = {p["authenticode_digest"]: p for p in manifest["payloads"]}
    problems: List[str] = []
    payload_pairs = []
    for rel in sorted(set(a) - set(b)):
        problems.append(f"missing from the signed installer: {rel}")
    for rel in sorted(set(b) - set(a)):
        problems.append(f"unexpected in the signed installer: {rel}")
    for rel in sorted(set(a) & set(b)):
        ha, hb = wpm.sha256_file(a[rel]), wpm.sha256_file(b[rel])
        if ha == hb:
            if ha in by_hash:
                problems.append(f"{rel}: a signable payload is in the signed installer UNSIGNED")
            continue
        if ha not in by_hash:
            problems.append(f"{rel}: changed, and it is not a signable payload ({ha[:12]} -> {hb[:12]})")
            continue
        payload = by_hash[ha]
        try:
            if not wpm.has_signature(b[rel]):
                problems.append(f"{rel}: the payload changed and carries no signature")
            elif wpm.authenticode_digest(b[rel], int(payload["size"])) != payload["authenticode_digest"]:
                problems.append(f"{rel}: the signed payload differs from the qualified one beyond its signature (authenticode digest {wpm.authenticode_digest(b[rel], int(payload['size']))[:12]} != {payload['authenticode_digest'][:12]})")
            elif signed_hashes is not None and signed_hashes.get(payload["authenticode_digest"]) != hb:
                problems.append(f"{rel}: the payload inside the installer ({hb[:12]}) is not the file that was signed ({str(signed_hashes.get(payload['authenticode_digest']))[:12]}): another signature, or another signing")
            else:
                payload_pairs.append({"role": payload["role"], "path": rel, "unsigned_sha256": ha, "signed_sha256": hb, "authenticode_digest": payload["authenticode_digest"]})
        except wpm.Refuse as e:
            problems.append(f"{rel}: {e}")
    if installed_uninstaller:
        up = next((p for p in manifest["payloads"] if p["role"] == "nsis-uninstaller"), None)
        if up is None:
            problems.append("the manifest names no NSIS uninstaller")
        else:
            try:
                if not wpm.has_signature(installed_uninstaller) or wpm.authenticode_digest(installed_uninstaller, int(up["size"])) != up["authenticode_digest"]:
                    problems.append("the installed uninstaller is unsigned or is not the qualified one beyond its signature")
                else:
                    payload_pairs.append({"role": "nsis-uninstaller", "path": "(installed) uninstall.exe", "unsigned_sha256": up["sha256"], "signed_sha256": wpm.sha256_file(installed_uninstaller),
                                          "authenticode_digest": up["authenticode_digest"]})
            except wpm.Refuse as e:
                problems.append(f"installed uninstaller: {e}")
    return {"files_compared": len(set(a) | set(b)), "payload_pairs": payload_pairs, "problems": problems, "ok": not problems}


def compare_uninstaller(manifest: dict, installed: str, signed_dir: Optional[str] = None, verify_fn=None, verifier: Optional[str] = None) -> List[str]:
    """The NSIS uninstaller is made while the setup is built and written at install time. After an install it must be the qualified one with its signature and nothing else:
    signed (a certificate table is not enough: the signature is VERIFIED, chain, signer, EKUs and timestamp), the same Authenticode digest as the manifest, and byte for byte
    the file that sign-inner signed (the one in the signed payload folder)."""
    up = next((p for p in manifest["payloads"] if p["role"] == "nsis-uninstaller"), None)
    if up is None:
        return ["the manifest names no NSIS uninstaller"]
    problems: List[str] = []
    try:
        if not wpm.has_signature(installed):
            return ["the installed uninstaller is not signed"]
        if wpm.authenticode_digest(installed, int(up["size"])) != up["authenticode_digest"]:
            return ["the installed uninstaller differs from the qualified one beyond its signature"]
    except wpm.Refuse as e:
        return [str(e)]
    if signed_dir is not None:
        signed = [os.path.join(d, n) for d, _, ns in os.walk(signed_dir) for n in ns if n.lower().endswith(".exe")]
        match = []
        for f in signed:
            try:
                if wpm.has_signature(f) and wpm.authenticode_digest(f, int(up["size"])) == up["authenticode_digest"]:
                    match.append(f)
            except wpm.Refuse:
                pass
        if len(match) != 1:
            problems.append(f"the signed payloads hold {len(match)} signed uninstallers, expected one")
        elif wpm.sha256_file(match[0]) != wpm.sha256_file(installed):
            problems.append(f"the installed uninstaller ({wpm.sha256_file(installed)[:12]}) is not the file sign-inner signed ({wpm.sha256_file(match[0])[:12]})")
    if verifier is not None:
        res = (verify_fn or wpm.verify_signatures)(verifier, [installed])
        if not res["ok"]:
            problems.append("the installed uninstaller's signature, chain, signer, EKUs or timestamp do not verify")
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compare")
    c.add_argument("--unsigned", required=True)
    c.add_argument("--signed", required=True)
    c.add_argument("--manifest", required=True)
    c.add_argument("--installed-uninstaller")
    c.add_argument("--out")
    u = sub.add_parser("check-uninstaller")
    u.add_argument("--manifest", required=True)
    u.add_argument("--installed", required=True)
    u.add_argument("--signed-payloads", help="the folder of the files sign-inner signed: the installed uninstaller must be byte-identical to one of them")
    u.add_argument("--verifier", help="verify_signature_v2.py: the installed uninstaller's signature is verified, not only present")
    u.add_argument("--out", help="the gate result (uninstaller-result.json), with the installed file's sha256 and path")
    a = ap.parse_args(argv)
    if a.cmd == "check-uninstaller":
        manifest = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
        r = compare_uninstaller(manifest, a.installed, a.signed_payloads, verifier=a.verifier)
        for p in r:
            print("PAYLOAD COMPARE: " + p, file=sys.stderr)
        if a.out:
            row = "the uninstaller the NSIS setup wrote is the qualified one, signed, and nothing else"
            Path(a.out).write_text(json.dumps({"schema": "redevops.windows-uninstaller-result/1", "results": [{"name": row, "status": "FAIL" if r else "PASS"}], "problems": r,
                                               "installed_path": os.path.basename(os.path.dirname(a.installed)) + "/" + os.path.basename(a.installed),
                                               "installed_sha256": wpm.sha256_file(a.installed), "signature_verified": bool(a.verifier), "compared_with_signed_payloads": bool(a.signed_payloads),
                                               "manifest_sha256": wpm.sha256_file(a.manifest)}, indent=1) + "\n", encoding="utf-8")
        print("the installed uninstaller is the qualified one, signed" if not r else "")
        return 1 if r else 0
    result = compare(a.unsigned, a.signed, json.loads(Path(a.manifest).read_text(encoding="utf-8")), a.installed_uninstaller)
    if a.out:
        Path(a.out).write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    for p in result["problems"]:
        print("PAYLOAD COMPARE: " + p, file=sys.stderr)
    print(f"payload compare: {result['files_compared']} files, {len(result['payload_pairs'])} signed payloads accounted for, {len(result['problems'])} problems")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
