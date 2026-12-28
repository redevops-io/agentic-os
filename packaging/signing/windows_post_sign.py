#!/usr/bin/env python3
"""The post-signing qualification of the Windows installers, and the signed link. Standard library only (the signature verifier it calls needs `signify`).

    windows_post_sign.py --arch x64|arm64 --manifest prebuild-manifest.json --unsigned DIR --signed DIR --signed-payloads DIR --verifier verify_signature_v2.py
                         --signing-run-id N --out DIR [--unsigned-extract-msi D --signed-extract-msi D --unsigned-extract-nsis D --signed-extract-nsis D]

Runs on a Windows runner with no credentials. It checks, and fails on any problem:
  1. the Authenticode signature, chain, code-signing EKU, signer CN and timestamp of EVERY signed payload and of both final installers (verify_signature_v2.py);
  2. every signed payload is a qualified payload signed (the same Authenticode digest as the prebuild manifest, a signature present, not identical to the unsigned one);
  3. the extracted content of each final installer against the extracted content of the qualified unsigned installer (windows_payload_compare.py): the same files, the same
     bytes, except the signable payloads, which may differ only by their signature; any unexpected file, missing file or other executable change fails;
and it writes signing-link.json: unsigned payload sha256 -> signed payload sha256, and unsigned installer sha256 -> signed installer sha256, bound to the prebuild manifest and this
signing run. The owner signs the post-sign record that carries its hash (presign_record.py link --windows-link). The NSIS uninstaller image may or may not be listed by the 7-Zip build that opens the
setup (it was, on the trial's runner); either way it is checked after an install (windows_payload_compare.py check-uninstaller), where it is the file the product's own uninstall entry names."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import windows_msi_tables as wmt  # noqa: E402
import windows_payload_compare as wpc  # noqa: E402
import windows_prebuild_manifest as wpm  # noqa: E402

def find(folder: str, suffix: str) -> str:
    found = sorted(str(p) for p in Path(folder).rglob("*") if p.is_file() and p.name.endswith(suffix))
    if len(found) != 1:
        raise wpm.Refuse(f"expected one *{suffix} in {folder}, found {len(found)}")
    return found[0]


PINNED_SEVEN_ZIP: Optional[str] = None            # set by --seven-zip: the workflow's hash-pinned 7-Zip, used for every extraction of this run


def seven_zip() -> str:
    if PINNED_SEVEN_ZIP:
        if not os.path.exists(PINNED_SEVEN_ZIP):
            raise wpm.Refuse(f"the pinned 7-Zip {PINNED_SEVEN_ZIP} is not there")
        return PINNED_SEVEN_ZIP
    for c in (shutil.which("7z"), shutil.which("7zz"), r"C:\Program Files\7-Zip\7z.exe"):
        if c and os.path.exists(c):
            return c
    raise wpm.Refuse("no 7-Zip on this machine: the installers cannot be opened")


def extract_nsis(setup: str, dest: str) -> None:
    r = subprocess.run([seven_zip(), "x", "-y", "-o" + dest, setup], capture_output=True, text=True)
    if r.returncode != 0:
        raise wpm.Refuse(f"7-Zip could not open the NSIS setup: {(r.stdout + r.stderr)[-300:]}")


def extract_msi(msi: str, dest: str) -> None:
    """msiexec /a on Windows (with the WinTrust revocation check off for this process tree and a hard bound, as the signing workflow's container listing does), msiextract elsewhere."""
    if os.name == "nt":
        subprocess.run(["reg", "add", r"HKCU\Software\Microsoft\Windows\CurrentVersion\WinTrust\Trust Providers\Software Publishing", "/v", "State", "/t", "REG_DWORD", "/d", "0x023c00", "/f"],
                       capture_output=True)
        r = subprocess.run(["msiexec", "/a", msi, "/qn", f"TARGETDIR={dest}"], capture_output=True, text=True, timeout=300)
    else:
        r = subprocess.run(["msiextract", "-C", dest, msi], capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise wpm.Refuse(f"the MSI could not be extracted ({r.returncode}): {(r.stdout + r.stderr)[-300:]}")
    drop_admin_copy(dest)


def drop_admin_copy(dest: str) -> None:
    """msiexec /a writes a copy of the package itself into the target folder (found on a Windows runner: it is the one file that differs between the qualified and the signed MSI by
    construction). It is the container, not its content: the container is verified and linked on its own."""
    for f in Path(dest).glob("*.msi"):
        f.unlink()


def verify_signatures(verifier: str, files: List[str]) -> Dict[str, object]:
    return wpm.verify_signatures(verifier, files)


def msi_tables(msi: str) -> dict:
    return wmt.dump(msi)


def msi_streams(msi: str) -> dict:
    return wmt.streams(seven_zip(), msi)


def webview2(msi: str, nsis: str) -> dict:
    return wpm.webview2_hashes(seven_zip(), msi, nsis)


def run(a: argparse.Namespace, extract_msi_fn=None, extract_nsis_fn=None, verify_fn=None, tables_fn=None, streams_fn=None, webview2_fn=None) -> dict:
    extract_msi_fn, extract_nsis_fn, verify_fn = extract_msi_fn or extract_msi, extract_nsis_fn or extract_nsis, verify_fn or verify_signatures
    tables_fn, streams_fn, webview2_fn = tables_fn or msi_tables, streams_fn or msi_streams, webview2_fn or webview2
    m = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    problems: List[str] = []
    unsigned = {"msi": find(a.unsigned, ".msi"), "nsis": find(a.unsigned, "-setup.exe")}
    signed = {"msi": find(a.signed, ".msi"), "nsis": find(a.signed, "-setup.exe")}
    for kind in ("msi", "nsis"):
        if wpm.sha256_file(unsigned[kind]) != m["installers"][kind]["sha256"]:
            problems.append(f"the unsigned {kind} installer is not the one the manifest names")
    payload_files = sorted(str(p) for p in Path(a.signed_payloads).rglob("*.exe"))
    problems += [f"signed payloads: {p}" for p in wpm.signed_payloads(argparse.Namespace(manifest=a.manifest, signed=a.signed_payloads))]
    sig = verify_fn(a.verifier, payload_files + [signed["msi"], signed["nsis"]])
    if not sig["ok"]:
        problems.append(f"signature verification: {sig['passed']} of {len(sig['files'])} files passed (exit {sig['exit']})")
    (out / "authenticode.json").write_text(json.dumps(sig, indent=1) + "\n", encoding="utf-8")
    signed_by_digest: Dict[str, str] = {}
    for f in payload_files:
        try:
            p = wpm.match_payload(f, m["payloads"])
            if p:
                signed_by_digest[p["authenticode_digest"]] = wpm.sha256_file(f)
        except wpm.Refuse:
            pass                                               # reported by the signed-payloads check above
    comparisons, pairs = {}, {}
    with tempfile.TemporaryDirectory() as tmp:
        for kind, fn in (("msi", extract_msi_fn), ("nsis", extract_nsis_fn)):
            ue, se = getattr(a, f"unsigned_extract_{kind}", None), getattr(a, f"signed_extract_{kind}", None)
            if not (ue and se):
                ue, se = os.path.join(tmp, kind, "unsigned"), os.path.join(tmp, kind, "signed")
                os.makedirs(ue)
                os.makedirs(se)
                fn(unsigned[kind], ue)
                fn(signed[kind], se)
            res = wpc.compare(ue, se, m, signed_hashes=signed_by_digest)
            comparisons[kind] = res
            (out / f"payload-compare-{kind}.json").write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
            problems += [f"{kind}: {p}" for p in res["problems"]]
            for pair in res["payload_pairs"]:
                pairs.setdefault(pair["role"], pair)
    # the signed payloads of the signing stage must be the ones inside the installers: every payload that an installer carries (all but the NSIS uninstaller, which the setup
    # writes at install time) was found inside at least one of them, and byte for byte the file that was signed (compare() fails on any other)
    for p in m["payloads"]:
        if p["role"] != "nsis-uninstaller" and p["role"] not in pairs:
            problems.append(f"the signed payload {p['name']} ({p['role']}) is in neither installer")
    # the MSI's tables, binary streams and summary against the qualified MSI's
    tables = wmt.compare(tables_fn(unsigned["msi"]), tables_fn(signed["msi"]), m, streams_fn(unsigned["msi"]), streams_fn(signed["msi"]))
    (out / "msi-tables-compare.json").write_text(json.dumps(tables, indent=1) + "\n", encoding="utf-8")
    problems += [f"msi tables: {p}" for p in tables["problems"]]
    wv_ok = True
    if m.get("webview2"):
        got = webview2_fn(signed["msi"], signed["nsis"])
        wv_ok = got == m["webview2"]
        if not wv_ok:
            problems.append(f"webview2: the Microsoft WebView2 offline installer inside the signed installers is not the one the prebuild recorded: {got} against {m['webview2']}")
    else:
        wv_ok = False
        problems.append("webview2: the prebuild manifest records no WebView2 offline installer hash")
    by_digest = {p["authenticode_digest"]: p for p in m["payloads"]}
    link_payloads = []
    for f in payload_files:
        p = wpm.match_payload(f, m["payloads"])
        if p:
            link_payloads.append({"role": p["role"], "unsigned_sha256": p["sha256"], "authenticode_digest": p["authenticode_digest"], "signed_sha256": wpm.sha256_file(f)})
    link = {"schema": "redevops.windows-signing-link/1", "arch": a.arch, "prebuild_manifest_sha256": wpm.sha256_file(a.manifest), "source": m["source"],
            "prebuild_run_id": m["workflow"]["run_id"], "signing_run_id": str(a.signing_run_id),
            "payloads": sorted(link_payloads, key=lambda x: x["role"]),
            "installers": {k: {"name": os.path.basename(signed[k]), "unsigned_sha256": m["installers"][k]["sha256"], "signed_sha256": wpm.sha256_file(signed[k])} for k in ("msi", "nsis")},
            "checks": {"signatures_verified": bool(sig["ok"]), "files_compared": {k: v["files_compared"] for k, v in comparisons.items()}, "problems": len(problems),
                       "embedded_payloads": {r: {"path": pr["path"], "signed_sha256": pr["signed_sha256"]} for r, pr in sorted(pairs.items())}}}
    if len(link["payloads"]) != len(m["payloads"]) or len({p["role"] for p in link["payloads"]}) != len(m["payloads"]):
        problems.append("the signed payloads do not cover every payload of the manifest exactly once")
    link["checks"]["problems"] = len(problems)
    (out / "signing-link.json").write_text(json.dumps(link, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    statuses = [sig["ok"], not [p for p in problems if p.startswith("signed payloads") or "cover every payload" in p or "is in neither installer" in p],
                comparisons["msi"]["ok"], comparisons["nsis"]["ok"], tables["ok"], wv_ok]
    rows = [{"name": n, "status": "PASS" if ok else "FAIL"} for n, ok in zip(wpm.POST_SIGN_ROWS, statuses)]
    assert len(rows) == len(wpm.POST_SIGN_ROWS)
    results_path = out / "post-sign-results.json"
    results_path.write_text(json.dumps({"arch": a.arch, "results": rows, "problems": problems}, indent=1) + "\n", encoding="utf-8")
    # the manual-evidence layout of the release gates (windows-signed-qualification, windows-signing-link): what this ran on, bound by hash
    (out / "tested.json").write_text(json.dumps({"artifact": "the signed Windows installers (post-signing qualification)", "sha256": wpm.sha256_file(results_path),
                                                  "installer_sha256": wpm.sha256_file(signed["msi"]), "nsis_installer_sha256": wpm.sha256_file(signed["nsis"])}, indent=1) + "\n", encoding="utf-8")
    return {"ok": not problems, "problems": problems, "link": link}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for n in ("arch", "manifest", "unsigned", "signed", "signed-payloads", "verifier", "signing-run-id", "out"):
        ap.add_argument("--" + n, required=True)
    for n in ("unsigned-extract-msi", "signed-extract-msi", "unsigned-extract-nsis", "signed-extract-nsis", "seven-zip"):
        ap.add_argument("--" + n)
    a = ap.parse_args(argv)
    global PINNED_SEVEN_ZIP
    PINNED_SEVEN_ZIP = a.seven_zip
    try:
        r = run(a)
    except (wpm.Refuse, OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"POST-SIGN QUALIFICATION REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    for p in r["problems"]:
        print("POST-SIGN: " + p, file=sys.stderr)
    print("post-sign qualification: " + ("every check passed" if r["ok"] else f"{len(r['problems'])} problems"))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
