#!/usr/bin/env python3
"""BEFORE the containers are signed: what the repackaged MSI and NSIS setup contain is the qualified unsigned installers' content with the signed payloads in place, and nothing else.
Standard library only; runs on the macOS runner of sign-container, before any credential, with a hash-pinned 7-Zip.

    windows_container_check.py --manifest M --unsigned-installers DIR --containers DIR --signed-payloads DIR --seven-zip 7zz --out result.json

Fails closed (exit 1) on any of:
  * a signed payload that is not a qualified payload signed, or a payload of the manifest with no signed file (windows_prebuild_manifest.py signed);
  * an unsigned installer that is not the one the manifest names, or a repackaged container that is missing;
  * the NSIS setup: any difference from the qualified setup except the payloads, each of which must be byte-for-byte the signed file (windows_payload_compare.py);
  * the MSI: the files inside its cabinet, as a set of hashes, are the qualified MSI's with each payload replaced by its signed file (the bundler names the files in a cabinet
    with random ids at every build, so a name cannot be compared, a hash can), and every other stream (the custom-action DLL, the icons, the WebView2 installer) is the same;
  * the Microsoft WebView2 offline installer inside either container is not the one the prebuild recorded: the bundler downloads it at bundle time from a moving Microsoft link, so
    a repackage some hours later can hold another one. That is not tampering, and it is not the qualified installer either: the run stops and the prebuild is repeated.
The MSI's tables (custom actions, properties, registry, services) are read by the Windows Installer COM object and compared after signing, by windows_post_sign.py; this check cannot
read them on macOS, and says so."""
import argparse
import collections
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import windows_msi_tables as wmt  # noqa: E402
import windows_payload_compare as wpc  # noqa: E402
import windows_prebuild_manifest as wpm  # noqa: E402


def extract(seven_zip: str, archive: str, dest: str) -> None:
    r = subprocess.run([seven_zip, "x", "-y", f"-o{dest}", archive], capture_output=True, text=True)
    if r.returncode != 0:
        raise wpm.Refuse(f"7-Zip could not open {os.path.basename(archive)}: {(r.stdout + r.stderr)[-300:]}")


def msi_content(seven_zip: str, msi: str, tmp: str) -> Dict[str, object]:
    """The streams that are not tables (by name and sha256), and the files inside the cabinets: a list of sha256, and by member name with the member's sha256 and MD5 (the bundler names the
    members with the File keys, which are random at every build: the list is for comparing, the names for tying a file to its content)."""
    root = os.path.join(tmp, "msi")
    extract(seven_zip, msi, root)
    wmt.nested(root)
    streams: Dict[str, str] = {}
    members: List[str] = []
    by_name: Dict[str, str] = {}
    md5s: Dict[str, bytes] = {}
    for f in sorted(Path(root).iterdir()):
        if not f.is_file() or f.name.startswith(("!", "[")):
            continue
        if f.name.lower().endswith(".cab"):
            cab_dir = os.path.join(tmp, "cab-" + f.name)
            extract(seven_zip, str(f), cab_dir)
            for m in Path(cab_dir).rglob("*"):
                if m.is_file():
                    members.append(wpm.sha256_file(m))
                    rel = str(m.relative_to(cab_dir))
                    if rel in by_name:
                        raise wpm.Refuse(f"two cabinet members are called {rel}")
                    by_name[rel] = members[-1]
                    md5s[rel] = hashlib.md5(m.read_bytes()).digest()
        else:
            streams[f.name] = wpm.sha256_file(f)
    if not members:
        raise wpm.Refuse("no file was found inside the MSI's cabinet: the MSI was not read")
    return {"streams": streams, "members": members, "by_name": by_name, "md5s": md5s}


def compare_msi(unsigned: dict, repackaged: dict, manifest: dict, signed_by_digest: Dict[str, str]) -> List[str]:
    problems: List[str] = []
    by_sha = {p["sha256"]: p for p in manifest["payloads"]}
    expected = collections.Counter()
    payloads_seen = collections.Counter()
    for h in unsigned["members"]:
        p = by_sha.get(h)
        if p is None:
            expected[h] += 1
        elif p["authenticode_digest"] in signed_by_digest:
            expected[signed_by_digest[p["authenticode_digest"]]] += 1
            payloads_seen[p["role"]] += 1
        else:
            problems.append(f"the payload {p['name']} is in the MSI and has no signed file")
    got = collections.Counter(repackaged["members"])
    for h in sorted((expected - got)):
        problems.append(f"MSI cabinet: a file the qualified MSI holds is missing from the repackaged one ({h[:12]}{' - the signed payload' if h in signed_by_digest.values() else ''})")
    for h in sorted((got - expected)):
        problems.append(f"MSI cabinet: a file the repackaged MSI holds is not in the qualified one, and is not a signed payload ({h[:12]})")
    us, rs = unsigned["streams"], repackaged["streams"]
    for n in sorted(set(us) | set(rs)):
        if us.get(n) != rs.get(n):
            problems.append(f"MSI stream {n}: {'missing' if n not in rs else 'new' if n not in us else 'changed'} in the repackaged MSI")
    if not payloads_seen:
        problems.append("no payload was found inside the qualified MSI: it was not read")
    return problems


def webview2_in(streams: Optional[Dict[str, str]], nsis_root: Optional[str]) -> Optional[str]:
    if streams is not None:
        found = [h for n, h in streams.items() if "webview2runtimeinstaller" in n.lower()]
        return found[0] if len(found) == 1 else None
    found = [wpm.sha256_file(f) for f in Path(nsis_root).rglob("*") if f.is_file() and "webview2runtimeinstaller" in f.name.lower()]
    return found[0] if len(found) == 1 else None


def run(a: argparse.Namespace) -> dict:
    m = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    problems: List[str] = list(wpm.signed_payloads(argparse.Namespace(manifest=a.manifest, signed=a.signed_payloads)))
    unsigned, repack = {}, {}
    for kind, suffix in (("msi", ".msi"), ("nsis", "-setup.exe")):
        u = [str(p) for p in Path(a.unsigned_installers).rglob("*") if p.is_file() and p.name.endswith(suffix)]
        r = [str(p) for p in Path(a.containers).rglob("*") if p.is_file() and p.name.endswith(suffix)]
        if len(u) != 1 or len(r) != 1:
            raise wpm.Refuse(f"expected one {kind} installer in each of the unsigned and the repackaged folder, found {len(u)} and {len(r)}")
        if wpm.sha256_file(u[0]) != m["installers"][kind]["sha256"]:
            problems.append(f"the unsigned {kind} installer is not the one the manifest names")
        unsigned[kind], repack[kind] = u[0], r[0]
    signed_by_digest = {}
    for d, _, names in os.walk(a.signed_payloads):
        for n in names:
            f = os.path.join(d, n)
            if n.lower().endswith(".exe"):
                try:
                    p = wpm.match_payload(f, m["payloads"])
                    if p:
                        signed_by_digest[p["authenticode_digest"]] = wpm.sha256_file(f)
                except wpm.Refuse:
                    pass
    with tempfile.TemporaryDirectory() as tmp:
        u_msi = msi_content(a.seven_zip, unsigned["msi"], os.path.join(tmp, "u"))
        r_msi = msi_content(a.seven_zip, repack["msi"], os.path.join(tmp, "r"))
        problems += [f"msi: {p}" for p in compare_msi(u_msi, r_msi, m, signed_by_digest)]
        ue, re_ = os.path.join(tmp, "nsis-u"), os.path.join(tmp, "nsis-r")
        extract(a.seven_zip, unsigned["nsis"], ue)
        extract(a.seven_zip, repack["nsis"], re_)
        nsis = wpc.compare(ue, re_, m, signed_hashes=signed_by_digest)
        problems += [f"nsis: {p}" for p in nsis["problems"]]
        if m.get("webview2"):
            got = {"msi": webview2_in(r_msi["streams"], None), "nsis": webview2_in(None, re_)}
            if got != m["webview2"]:
                problems.append(f"webview2: the Microsoft WebView2 offline installer in the repackaged containers is not the one the prebuild recorded ({got} against {m['webview2']}): the bundler downloaded another; repeat the prebuild")
        else:
            problems.append("webview2: the prebuild manifest records no WebView2 offline installer hash")
    result = {"schema": "redevops.windows-container-check/1", "manifest_sha256": wpm.sha256_file(a.manifest), "containers": {k: {"name": os.path.basename(v), "sha256": wpm.sha256_file(v)} for k, v in repack.items()},
              "msi_cabinet_files": len(r_msi["members"]), "nsis_files_compared": nsis["files_compared"], "problems": problems, "ok": not problems}
    Path(a.out).write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    return dict(result, contents={"unsigned_msi": u_msi, "repackaged_msi": r_msi, "signed_by_digest": signed_by_digest})


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for n in ("manifest", "unsigned-installers", "containers", "signed-payloads", "seven-zip", "out"):
        ap.add_argument("--" + n, required=True)
    a = ap.parse_args(argv)
    try:
        r = run(a)
    except (wpm.Refuse, OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"CONTAINER CHECK REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    for p in r["problems"]:
        print("CONTAINER CHECK: " + p, file=sys.stderr)
    print("container check: " + ("the repackaged containers are the qualified installers with the signed payloads in place" if r["ok"] else f"{len(r['problems'])} problems"))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
